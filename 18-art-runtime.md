# 第18章：ART 运行时

Android 运行时（ART）是每个 Android 应用程序核心的托管执行环境。它加载、验证并执行 DEX 字节码——这些字节码是 Java 和 Kotlin 源文件编译后的产物。ART 在 Android 5.0（Lollipop）中取代了 Dalvik 虚拟机（Dalvik），自那以后经历了巨大的转变：从一个简单的“解释器加 AOT”模型，演进为一个复杂的多层级编译引擎，具备并发垃圾回收、基于设备配置文件引导的优化，以及通过主线项目（Project Mainline）实现的模块化交付能力。

本章将追溯 Android 上托管代码的完整生命周期——从 DEX 文件格式，到提前编译和即时编译，再到内存管理与原生互操作——所有内容均扎根于 AOSP 源代码。
## 18.1 ART 架构

### 18.1.1 目录布局

`art/` 下的 ART 项目组织为以下主要子目录：

| 目录 | 用途 |
|-----------|---------|
| `runtime/` | 核心运行时：类链接器、GC、JIT、JNI、线程 |
| `compiler/` | 优化编译器后端（13 个子目录） |
| `dex2oat/` | 提前编译器驱动（7 个子目录） |
| `libdexfile/` | DEX 文件解析与验证库 |
| `libartbase/` | ART 各组件共用的基础工具 |
| `libartpalette/` | 平台抽象层 |
| `libartservice/` | ART 系统服务（artd） |
| `libarttools/` | 命令行工具实用程序 |
| `libprofile/` | 画像数据读写 |
| `libnativebridge/` | 用于 ISA 翻译的 NativeBridge 接口 |
| `libnativeloader/` | 按应用加载原生库 |
| `libelffile/` | 用于 OAT 文件的 ELF 文件读取 |
| `odrefresh/` | OTA 更新后设备端刷新 |
| `openjdkjvm/` | JVM 接口实现 |
| `openjdkjvmti/` | 用于调试的 JVMTI 代理实现 |
| `artd/` | ART 守护进程（dexopt 服务） |
| `perfetto_hprof/` | Perfetto 堆分析器集成 |
| `dalvikvm/` | `dalvikvm` 命令行启动器 |
| `dexdump/` | DEX 文件转储工具 |
| `oatdump/` | OAT 文件转储工具 |
| `profman/` | Profile 管理工具 |
| `sigchainlib/` | 信号链库 |
| `disassembler/` | 机器码反汇编 |
| `tools/` | 杂项辅助脚本与工具 |
| `test/` | 测试基础架构与测试用例 |
| `benchmark/` | 性能基准测试 |
| `build/` | 构建系统集成 |

### 18.1.2 运行时单例

`Runtime` 类是拥有所有主要子系统的中心单例。
它在 `art/runtime/runtime.h` 中声明，并在 `art/runtime/runtime.cc` 中跨约 3,000 行实现。

```
// art/runtime/runtime.h, line 130
class Runtime {
 public:
  static bool Create(RuntimeArgumentMap&& runtime_options)
      SHARED_TRYLOCK_FUNCTION(true, Locks::mutator_lock_);

  bool Start() UNLOCK_FUNCTION(Locks::mutator_lock_);

  static Runtime* Current() {
    return instance_;
  }
  ...
};
```

`Runtime` 拥有的关键子系统：

- **ClassLinker** -- 类加载、链接、验证、解析
- **Heap**（gc::Heap）-- 托管堆、垃圾收集器
- **Jit**（jit::Jit）-- JIT 编译器前端、线程池、性能分析
- **JitCodeCache** -- 已编译代码存储、代码的垃圾回收
- **JavaVMExt** -- JNI JavaVM 实现、原生库管理
- **InternTable** -- 字符串驻留（String Interning）
- **ThreadList** -- 线程管理、挂起、检查点
- **OatFileManager** -- OAT 文件发现与加载
- **MonitorList** / **MonitorPool** -- 对象监视器（Monitor）管理
- **SignalCatcher** -- SIGQUIT 处理器，用于 ANR 转储
- **Instrumentation** -- 方法入口/出口钩子（Hooks）
- **Trace** -- 方法追踪
- **RuntimeCallbacks** -- 插件与代理的扩展点

### 18.1.3 运行时启动序列

当 Zygote 进程启动，或直接调用 `dalvikvm` 时，运行时遵循以下初始化序列：

1. **解析选项** -- `Runtime::ParseOptions()` 处理命令行标志，如堆大小、编译器过滤器和 GC 配置。
2. **创建运行时** -- `Runtime::Create()` 分配并初始化单例 `Runtime` 实例。
3. **初始化堆** -- `gc::Heap` 构造函数创建内存空间（区域空间、大对象空间、不可移动空间）并选择垃圾收集器。
4. **加载启动映像** -- `ClassLinker::InitFromBootImage()` 将预编译的启动映像（`.art` 文件）映射到内存，加载基础类，如 `java.lang.Object`、`java.lang.String` 等。
5. **初始化类链接器** -- 注册启动类路径 DEX 文件，建立 DexCache 对象，初始化驻留表。
6. **创建 JIT** -- 如果启用 JIT 编译（应用进程默认启用），`Jit::Create()` 加载编译器共享库并创建 JIT 线程池。
7. **启动** -- `Runtime::Start()` 转换为完全运行状态：启动信号捕获线程、堆任务处理器和终结器守护线程。

```
// art/runtime/runtime.cc, lines 96-97 (include chain)
#include "jit/jit.h"
#include "jit/jit_code_cache.h"
```

### 18.1.4 Zygote 与进程模型

ART 严重依赖 Zygote 进程模型来实现高效的进程创建：

1. **Zygote 启动** -- Zygote 进程启动 ART 运行时，加载启动映像，并预初始化常用类。
2. **Fork** -- 当需要新的应用进程时，Zygote 执行 `fork()`。子进程继承：
   - 整个启动映像内存映射（共享、只读）
   - 已加载的类及其元数据
   - 驻留表（Intern Table）
   - JIT 代码缓存（在 Zygote JIT 模式下）
3. **特化** -- 子进程通过以下操作进行特化：
   - 加载应用的 DEX 文件和 OAT 文件
   - 创建应用特定的类加载器
   - 根据应用的内存类别调整 GC 配置
   - 启动 JIT 线程池

此模型意味着 ART 运行时的启动成本仅在 Zygote 中支付一次，所有应用通过写时复制（Copy-on-Write）语义共享启动映像的内存页面。

```mermaid
flowchart TD
    A["Zygote Process"] -->|"fork()"| B["App Process 1"]
    A -->|"fork()"| C["App Process 2"]
    A -->|"fork()"| D["App Process N"]

    E["Boot Image\n(.art/.oat/.vdex)"] -->|"shared mmap"| A
    E -->|"inherited"| B
    E -->|"inherited"| C
    E -->|"inherited"| D

    B --> F["App DEX/OAT"]
    C --> G["App DEX/OAT"]
    D --> H["App DEX/OAT"]
```

用于 Zygote 操作的关键运行时方法：

```
// art/runtime/runtime.h (selected methods)
bool IsZygote() const { return is_zygote_; }
bool IsPrimaryZygote() const { return is_primary_zygote_; }
bool IsSystemServer() const { return is_system_server_; }

void SetAsSystemServer() {
  is_system_server_ = true;
  is_zygote_ = false;
  is_primary_zygote_ = false;
}
```

### 18.1.5 应用映像

除了启动映像，ART 还可以为每个应用创建应用映像，捕获该应用的预初始化类状态。应用映像由 `dex2oat` 在使用 `speed-profile` 过滤器时创建，并与 `.oat` 文件一起存储为 `.art` 文件。

应用映像包含：

- 来自应用 DEX 文件的预初始化类
- 应用使用的已解析字符串
- 应用 DEX 文件的 DexCache 条目

在应用启动时，运行时将应用映像映射到堆中，避免了重新加载和重新初始化这些类的开销。这显著降低了包含大量类的应用的冷启动延迟。

### 18.1.6 编译流水线概览

ART 使用多层编译策略：

```mermaid
flowchart LR
    A[".java / .kt\nsource"] --> B["javac / kotlinc"]
    B --> C["D8 / R8\n(DEX compiler)"]
    C --> D[".dex files\n(in APK)"]
    D --> E{"Install time"}
    E -->|"AOT"| F["dex2oat"]
    F --> G[".oat file\n(native code)"]
    F --> H[".vdex file\n(verified DEX)"]
    F --> I[".art file\n(app image)"]
    D --> J{"Run time"}
    J -->|"Interpret"| K["Nterp\ninterpreter"]
    J -->|"JIT compile"| L["Optimizing\ncompiler"]
    L --> M["JIT code\ncache"]
    K --> N["Profile\ndata (.prof)"]
    N -->|"Next install\nor bg-dexopt"| F
```

该流水线支持多种“编译器过滤器”（Compiler Filters），控制 `dex2oat` 执行哪些工作（参见 18.3.3 节）。

### 18.1.7 执行模式

ART 为给定方法提供四种执行模式：

1. **解释器（Nterp）** -- 一个手写汇编解释器，逐条执行 DEX 字节码指令。Nterp 针对各架构（ARM64、x86-64、RISC-V）进行了优化，并同时收集画像数据。
2. **基线 JIT** -- 一种快速、非优化的 JIT 编译，为达到热度阈值的方法快速生成原生代码。
3. **优化 JIT** -- 对热点方法进行完全优化的编译。
4. **AOT（dex2oat）** -- 存储在 OAT 文件中的提前编译原生代码。

`art/runtime/compilation_kind.h` 中的 `CompilationKind` 枚举定义了：

```
// art/runtime/compilation_kind.h, lines 27-32
enum class CompilationKind {
  kOsr = 0,        // On-Stack Replacement
  kFast = 1,       // Fast (pattern-matched) compilation
  kBaseline = 2,   // Non-optimizing baseline
  kOptimized = 3,  // Full optimization
};
```

### 18.1.8 Nterp：快速解释器

Nterp（下一代 TeRP，发音为“en-terp”）是 ART 的主解释器。与传统的基于 C++ switch 的解释器不同，Nterp 是为每个支持的架构手写的汇编语言。这消除了 C++ 函数调用的开销，并实现了寄存器到寄存器的 DEX 字节码执行。

源码：`art/runtime/interpreter/mterp/`（架构特定的汇编文件）。

Nterp 的主要特性：

1. **直接线程化** -- 每个 DEX 指令处理程序直接跳转到下一条指令的处理程序，避免了 switch 分派开销。
2. **寄存器映射** -- DEX 虚拟寄存器映射到栈上的连续内存区域，常用寄存器保存在机器寄存器中。
3. **内联缓存** -- Nterp 在虚调用点记录接收者类型信息，供 JIT 内联器使用。
4. **热度计数** -- 每次方法调用和向后分支都会递减热度计数器。当计数器归零时，通知 JIT。
5. **GC 协作** -- Nterp 在向后分支和方法入口处包含安全点检查，以便 GC 暂停。

Nterp 在启动延迟（零编译时间）和执行速度（比简单的 C++ 解释器快 2-5 倍）之间取得了良好平衡。

### 18.1.9 线程模型

ART 通过 `Thread` 类（`art/runtime/thread.h`）和 `ThreadList` 类（`art/runtime/thread_list.h`）管理 Java 线程。

每个 `Thread` 对象包含：

- **线程局部状态** -- 当前状态（Runnable、Native、Suspended、WaitingForGc 等）
- **托管栈** -- 用于栈遍历的托管帧链
- **JNI 局部引用** -- 线程局部的 JNI 引用表
- **TLAB** -- 用于快速对象分配的线程局部分配缓冲区（Thread-Local Allocation Buffer）
- **标记栈** -- 用于并发 GC 的线程局部标记栈
- **异常** -- 当前挂起的异常
- **类表** -- 用于事务期间快速类查找

线程状态控制 GC 协作：

```mermaid
flowchart LR
    START(( )) -->|Thread created| kStarting
    kStarting -->|Thread started| kRunnable
    kRunnable -->|JNI call| kNative
    kNative -->|JNI return| kRunnable
    kRunnable -->|GC checkpoint| kSuspended
    kSuspended -->|GC complete| kRunnable
    kRunnable -->|Object.wait| kWaiting
    kWaiting -->|notify| kRunnable
    kRunnable -->|Monitor enter| kBlocked
    kBlocked -->|Monitor acquired| kRunnable
    kRunnable -->|Thread exit| kTerminated
```

只有处于 `kRunnable` 状态的线程才能访问托管堆。GC 在执行某些操作前，要求所有变更者线程到达安全点（转换出 kRunnable 状态）。

### 18.1.10 锁基础设施

ART 使用定义明确的锁层次结构来防止死锁。该层次通过注解（`REQUIRES`、`REQUIRES_SHARED`、`GUARDED_BY`）和编译时检查来强制执行。

关键锁（按获取顺序）：

1. **mutator_lock_** -- 主要的读写锁，将变更者线程（读者）与 GC（独占写者）分开。大多数运行时操作以共享模式持有此锁。
2. **heap_bitmap_lock_** -- 在标记和清除期间保护 GC 位图。
3. **classlinker_classes_lock_** -- 在类加载期间保护类表。
4. **dex_lock_** -- 保护已注册 DEX 文件的列表。
5. **jni_libraries_lock_** -- 保护原生库表。
6. **thread_list_lock_** -- 保护全局线程列表。

### 18.1.11 信号链库

信号链库（`art/sigchainlib/`）提供信号处理管理，使 ART 的信号处理器能与应用程序和 NDK 信号处理器共存。当信号到达时：

1. ART 的处理器首先获得处理机会。
2. 如果 ART 未处理（非托管错误），则链式调用下一个处理器。
3. 如果没有处理器处理，则执行默认操作。

这对于以下场景至关重要：

- 空指针异常检测（SIGSEGV）
- 栈溢出检测（SIGSEGV/SIGBUS）
- GC 隐式挂起（读屏障页上的 SIGSEGV）
- ANR 转储生成（SIGQUIT）

### 18.1.12 异常处理

ART 的异常处理遵循 Java 异常模型：

1. **抛出（Throw）** -- 执行 `throw` 指令时，运行时在当前线程上设置挂起异常。
2. **展开（Unwind）** -- 栈遍历器在调用栈中向上查找匹配的 `catch` 处理程序。
3. **捕获（Catch）** -- 如果找到匹配的处理程序，执行会在处理程序的 PC 处恢复。捕获的异常通过 `move-exception` 指令存储到特殊寄存器中。
4. **未捕获** -- 如果未找到处理程序，则调用线程的 `UncaughtExceptionHandler`。

对于编译代码，异常处理使用栈映射（Stack Map）确定每个 PC 上的活跃处理程序。对于解释代码，则查阅 CodeItem 中的 try-item 表。

`CommonThrows` 模块（`art/runtime/common_throws.h`）提供常见异常的工厂函数：

```
// art/runtime/common_throws.h (selected)
void ThrowNullPointerExceptionForFieldAccess(ArtField*, bool is_read);
void ThrowNullPointerExceptionForMethodAccess(uint32_t method_idx, InvokeType);
void ThrowArrayIndexOutOfBoundsException(int index, int length);
void ThrowClassCastException(ObjPtr<mirror::Class> actual, ObjPtr<mirror::Class> expected);
void ThrowArithmeticExceptionDivideByZero();
void ThrowStackOverflowError(Thread* self);
void ThrowNoSuchMethodError(InvokeType, mirror::Class*, std::string_view, Signature);
void ThrowNoSuchFieldError(std::string_view scope, mirror::Class*, std::string_view);
```

### 18.1.13 监视器与同步

Java 的 `synchronized` 关键字和 `Object.wait()` / `Object.notify()` 通过监视器系统（`art/runtime/monitor.h`）实现。

#### 瘦锁（Thin Locks）与胖锁（Fat Locks）

ART 使用两级锁定方案：

1. **瘦锁** -- 对于无竞争的同步，瘦锁直接存储在对象的锁字（每个对象的第一个字）中。瘦锁获取是单次 CAS（比较并交换）操作：

      ```
      Lock Word layout (32 bits):
      [31:30] State (00=unlocked, 01=thin, 10=fat, 11=hash)
      [29:16] Lock count (recursion depth for thin locks)
      [15:0]  Thread ID (for thin locks)
      ```

2. **胖锁** -- 当检测到竞争（另一个线程试图获取由其他线程持有的瘦锁）时，瘦锁被“膨胀”为胖锁。胖锁使用 `Monitor` 对象和条件变量，以支持 `wait()` / `notify()`。

```mermaid
stateDiagram-v2
    [*] --> Unlocked
    Unlocked --> ThinLocked: CAS succeeds
    ThinLocked --> Unlocked: Release
    ThinLocked --> ThinLocked: Recursive lock - increment count
    ThinLocked --> FatLocked: Contention detected - inflate
    FatLocked --> Unlocked: Release - deflate if possible
    FatLocked --> Waiting: Object.wait
    Waiting --> FatLocked: notify or notifyAll
```

#### 监视器池（Monitor Pool）

`MonitorPool`（`art/runtime/monitor_pool.h`）预分配 Monitor 对象，以避免在锁膨胀期间进行分配（这可能在不适当的时候触发 GC）。

### 18.1.14 内联函数（Intrinsics）

ART 将某些 Java 方法识别为“内联函数”，并提供绕过正常调用序列的优化实现。内联函数在架构特定的代码生成器中实现，为以下方面提供显著加速：

- **数学运算** -- `Math.abs()`、`Math.min()`、`Math.max()`、`Math.sqrt()` 直接使用硬件指令。
- **字符串操作** -- `String.charAt()`、`String.compareTo()`、`String.equals()` 使用优化的汇编。
- **对象操作** -- `Object.getClass()` 直接读取类字段。
- **系统操作** -- `System.arraycopy()` 使用优化的内存拷贝。
- **Unsafe 操作** -- `Unsafe.compareAndSwapInt()` 等使用硬件 CAS 指令。
- **线程操作** -- `Thread.currentThread()` 直接读取线程局部存储。

内联函数的识别由 `ArtMethod::access_flags_` 中的 `kAccIntrinsic` 访问标志位控制。具体的内联函数通过访问标志中的额外位标识：

```
// art/runtime/art_method.h, lines 256-258
bool IsIntrinsic() const {
  return IsIntrinsic(GetAccessFlags());
}
```

### 18.1.15 内存表示

ART 为对象使用特定的内存表示，这些表示经过精心设计以优化性能：

#### 对象布局

每个 Java 对象以一个双字头部开始：

1. **锁字**（32 位）-- 监视器状态、哈希码或 GC 转发指针。
2. **类指针**（32 位，压缩）-- 引用 `mirror::Class` 对象。

实例字段紧随头部之后，按最小化填充的顺序排列：

- 引用优先（以便 GC 扫描效率）
- 然后是 64 位字段、32 位字段、16 位字段、8 位字段

#### 数组布局

数组在对象头部之后有一个额外的字：

- **长度**（32 位）-- 元素数量

数组元素紧随长度字段之后，按其自然对齐方式对齐。

#### 字符串布局

`java.lang.String` 对象包含：

- 对象头部（锁字 + 类指针）
- `count`（32 位）-- 字符数
- `hash`（32 位）-- 缓存的哈希码
- 字符数据（内嵌在字段之后）

字符串可能使用 UTF-16 或压缩（Latin-1）编码。编码由 `count` 字段中的一个标志指示。

### 18.1.16 关键数据结构

#### ArtMethod

每个 Java/Kotlin 方法内部由 `ArtMethod` 对象表示（在 `art/runtime/art_method.h` 第 89 行声明）。`ArtMethod` 不是托管的 GC 对象——它在 LinearAlloc 中分配，并由托管对象 `java.lang.reflect.Method` 所指向。

```
// art/runtime/art_method.h, lines 89-99
class EXPORT ArtMethod final {
 public:
  DECLARE_RUNTIME_DEBUG_FLAG(kCheckDeclaringClassState);
  static constexpr uint32_t kRuntimeMethodDexMethodIndex = 0xFFFFFFFF;

  ArtMethod() : access_flags_(0), dex_method_index_(0),
      method_index_(0), hotness_count_(0) { }
  ...
};
```

关键字段包括：

- `declaring_class_` -- 指向声明类 `mirror::Class` 的 GC 根
- `access_flags_` -- 方法修饰符和运行时标志（为并发访问设计为原子）
- `dex_method_index_` -- DEX 文件的 method_id 表中的索引
- `method_index_` -- vtable 或 iftable 索引
- `hotness_count_` -- JIT 用于画像的计数器
- `ptr_sized_fields_.data_` -- 指向 DEX CodeItem（对于解释方法）或画像信息
- `ptr_sized_fields_.entry_point_from_quick_compiled_code_` -- 指向编译代码或跳转桩（Trampoline）的函数指针

入口点字段是 ART 选择执行模式的机制：它可以指向解释器桥接、JIT 编译代码、AOT 编译代码或解析跳转桩（用于未解析方法）。

ArtMethod 提供了丰富的查询方法，用于检查方法属性：

```
// art/runtime/art_method.h, lines 168-234 (selected)
bool IsPublic() const { return (GetAccessFlags() & kAccPublic) != 0; }
bool IsPrivate() const { return (GetAccessFlags() & kAccPrivate) != 0; }
bool IsStatic() const { return (GetAccessFlags() & kAccStatic) != 0; }
bool IsConstructor() const { return (GetAccessFlags() & kAccConstructor) != 0; }
bool IsDirect() const {
  constexpr uint32_t direct = kAccStatic | kAccPrivate | kAccConstructor;
  return (GetAccessFlags() & direct) != 0;
}
bool IsSynchronized() const {
  constexpr uint32_t synchonized = kAccSynchronized | kAccDeclaredSynchronized;
  return (GetAccessFlags() & synchonized) != 0;
}
bool IsFinal() const { return (GetAccessFlags() & kAccFinal) != 0; }
bool IsIntrinsic() const { return (GetAccessFlags() & kAccIntrinsic) != 0; }
```

“直接”方法与“虚拟”方法的区别对于分派至关重要：

- **直接方法**（静态、私有、构造函数）直接分派到其实现——无需 vtable 查找。
- **虚拟方法**（其他一切）通过 vtable 或接口方法表（IMT）进行分派。

#### ArtMethod 入口点

```mermaid
flowchart TD
    A["Method Invocation"] --> B{"entry_point_from_\nquick_compiled_code_"}
    B -->|"Resolution\ntrampoline"| C["art_quick_resolution_trampoline\n(unresolved method)"]
    B -->|"Interpreter\nbridge"| D["art_quick_to_interpreter_bridge\n(interpreted method)"]
    B -->|"Generic JNI\ntrampoline"| E["art_quick_generic_jni_trampoline\n(native method, unregistered)"]
    B -->|"Compiled code\npointer"| F["Direct execution\n(JIT or AOT compiled)"]
    B -->|"Nterp\nentry"| G["Nterp interpreter\n(fast interpreter)"]
    C --> H["Resolve method,\npatch entry point"]
    H --> B
```

#### mirror::Class

已加载类的托管表示。包含 vtable、iftable（接口表）、字段数组、方法数组以及类状态（已验证、已初始化等）。作为托管对象，`mirror::Class` 实例存在于 GC 堆上，并受垃圾回收和重定位影响。

`mirror::Class` 的关键组件：

- **vtable** -- 用于虚方法分派的 `ArtMethod*` 数组
- **iftable** -- 将接口映射到其方法数组的接口表
- **imt** -- 接口方法表（基于哈希的快速分派）
- **sfields** -- 静态字段数组
- **ifields** -- 实例字段数组
- **class_size** -- 该类实例的大小
- **status** -- 当前类状态（已加载、已验证、已初始化等）
- **class_loader** -- 加载该类的 ClassLoader 的引用
- **class_flags** -- 一个 `uint32_t` 位集（`art/runtime/mirror/class_flags.h`），GC 和运行时用它来实现快速路径，而无需检查整个类。常见情况是 `kClassFlagNormal`；其他位标记字符串、数组、引用类、类加载器、dex 缓存，以及（Android 17）记录类和值类。确切布局以及 Android 17 如何重构记录类将在 18.11 节中介绍。

#### DexCache

每个 DEX 文件一个的缓存，包含已解析的字符串、类型、方法和字段。加速重复查找，无需从 DEX 文件重新解析。

DexCache 在 ClassLinker 打开 DEX 文件时创建，并作为托管对象 `mirror::DexCache` 存储在堆上。它包含：

- **已解析字符串数组** -- 将 `StringIndex` 映射到 `mirror::String*`
- **已解析类型数组** -- 将 `TypeIndex` 映射到 `mirror::Class*`
- **已解析方法数组** -- 将方法索引映射到 `ArtMethod*`
- **已解析字段数组** -- 将字段索引映射到 `ArtField*`

未解析条目包含 `null`（或 `GcRoot<nullptr>`），在首次访问时触发解析。

#### InternTable

驻留表存储 `java.lang.String` 对象的规范实例。当调用 `String.intern()` 时，驻留表返回规范实例（如果存在），或者插入该字符串并返回。启动映像预先用常用字符串填充驻留表。

#### LinearAlloc

一个指针碰撞分配器，用于从不单独释放的运行时元数据（仅在整个类加载器卸载时释放）。用于：

- `ArtMethod` 数组
- `ArtField` 数组
- 类表
- IMT 冲突表
- DexCache 后备存储

---
## 18.2 DEX 文件格式

DEX（Dalvik Executable）文件是 ART 使用的字节码容器。与 Java 的 `.class` 文件（每个类一个文件）不同，单个 `.dex` 文件会将编译单元中的所有类打包成一个经过去重并与内存映射访问适配的单一结构。

源码位置：`art/libdexfile/`（解析和校验 DEX 文件的库）。

### 18.2.1 头部结构

DEX 头部定义在 `art/libdexfile/dex/dex_file.h` 中：

```
// art/libdexfile/dex/dex_file.h, lines 134-179
struct Header {
  Magic magic_ = {};              // "dex\n035\0" or similar
  uint32_t checksum_ = 0;        // adler32 of everything except magic and this field
  Sha1 signature_ = {};          // SHA-1 hash of the rest of the file
  uint32_t file_size_ = 0;       // size of entire file
  uint32_t header_size_ = 0;     // offset to start of next section
  uint32_t endian_tag_ = 0;      // 0x12345678
  uint32_t link_size_ = 0;       // unused
  uint32_t link_off_ = 0;        // unused
  uint32_t map_off_ = 0;         // offset to map list
  uint32_t string_ids_size_ = 0; // number of StringIds
  uint32_t string_ids_off_ = 0;  // file offset of StringIds array
  uint32_t type_ids_size_ = 0;   // number of TypeIds
  uint32_t type_ids_off_ = 0;    // file offset of TypeIds array
  uint32_t proto_ids_size_ = 0;  // number of ProtoIds
  uint32_t proto_ids_off_ = 0;   // file offset of ProtoIds array
  uint32_t field_ids_size_ = 0;  // number of FieldIds
  uint32_t field_ids_off_ = 0;   // file offset of FieldIds array
  uint32_t method_ids_size_ = 0; // number of MethodIds
  uint32_t method_ids_off_ = 0;  // file offset of MethodIds array
  uint32_t class_defs_size_ = 0; // number of ClassDefs
  uint32_t class_defs_off_ = 0;  // file offset of ClassDef array
  uint32_t data_size_ = 0;       // size of data section
  uint32_t data_off_ = 0;        // file offset of data section
};
```

DEX 版本 41（魔数 `dex\n041\0`）增加了*容器*支持：多个逻辑 DEX 文件被拼接成一个连续的二进制块，每个文件携带两个额外的头部字，指向其所在的封闭容器。DEX 容器版本常量是 `DexFile::kDexContainerVersion = 41`（`art/libdexfile/dex/dex_file.h`，第 112 行），对应的扩展头部为 `HeaderV41`：

```
// art/libdexfile/dex/dex_file.h, lines 181-184
struct HeaderV41 : public Header {
  uint32_t container_size_ = 0;  // total size of all dex files in the container
  uint32_t header_offset_ = 0;   // offset of this dex's header in the container
};
```

对于 V41 或更高版本的文件（即使容器只包含一个 DEX 文件），`DexFile::HasDexContainer()` 也会返回 true，而 `GetDexContainerRange()` 通过从 `Begin()` 回溯 `header_offset_` 字节，并跨越 `container_size_` 字节来重建整个容器的跨度（`art/libdexfile/dex/dex_file.h`，第 291-303 行）。加载器对多入口处理的关键依赖于此：在 `art/libdexfile/dex/dex_file_loader.h`（第 113 行）中，每个版本 `>= kDexContainerVersion` 的非主 DEX 文件都作为容器入口打开，加载器在消费完最后一个入口后会通过断言 `IsDexContainerLastEntry()`（第 213 行）确认。Android 17 的两项安全加固修补了这条路径：校验器现在会拒绝头部中声明的 `container_size_` 超过实际映射大小的文件（"[V41] Check that the claimed size is LE than the actual size"），并且加载器会忽略容器尾部多余的字节，因此一个普通的 `.dex` 文件必须恰好包含一个容器（"Ensure we ignore superfluous data after dex container"）。有关 V41 部署如何与性能剖析（profiles）和 dex2oat 交互，请参阅第 18.11 节（Android 17 变更）。

### 18.2.2 文件布局

```mermaid
block-beta
    columns 1
    A["Header (112 bytes)"]
    B["string_ids\n(array of StringId)"]
    C["type_ids\n(array of TypeId)"]
    D["proto_ids\n(array of ProtoId)"]
    E["field_ids\n(array of FieldId)"]
    F["method_ids\n(array of MethodId)"]
    G["class_defs\n(array of ClassDef)"]
    H["call_site_ids"]
    I["method_handles"]
    J["data section\n(code items, string data,\ntype lists, annotations,\ndebug info, etc.)"]
    K["map list"]
```

### 18.2.3 索引表

DEX 格式使用索引表对数据进行去重。每个表是固定大小结构的数组，整个文件中大量使用指向这些表的索引。

**StringId**（`art/libdexfile/dex/dex_file_structs.h`，第 52 行）：
```
struct StringId {
  uint32_t string_data_off_;  // offset to MUTF-8 string data
};
```

**TypeId**（第 60 行）：
```
struct TypeId {
  dex::StringIndex descriptor_idx_;  // index into string_ids
};
```

**FieldId**（第 68 行）：
```
struct FieldId {
  dex::TypeIndex class_idx_;   // defining class
  dex::TypeIndex type_idx_;    // field type
  dex::StringIndex name_idx_;  // field name
};
```

**MethodId**（第 89 行）：
```
struct MethodId {
  dex::TypeIndex class_idx_;   // defining class
  dex::ProtoIndex proto_idx_;  // method prototype (return type + parameters)
  dex::StringIndex name_idx_;  // method name
};
```

**ProtoId**（第 78 行）：
```
struct ProtoId {
  dex::StringIndex shorty_idx_;     // shorty descriptor (e.g., "VIL")
  dex::TypeIndex return_type_idx_;  // return type
  uint16_t pad_;                    // alignment padding
  uint32_t parameters_off_;         // offset to TypeList for parameters
};
```

### 18.2.4 ClassDef 与类数据

**ClassDef** 结构体（`art/libdexfile/dex/dex_file_structs.h`，第 108 行）定义了一个类：

```
struct ClassDef {
  dex::TypeIndex class_idx_;       // this class's type
  uint16_t pad1_;
  uint32_t access_flags_;          // ACC_PUBLIC, ACC_FINAL, etc.
  dex::TypeIndex superclass_idx_;  // superclass type
  uint16_t pad2_;
  uint32_t interfaces_off_;        // offset to TypeList of interfaces
  dex::StringIndex source_file_idx_;  // source file name
  uint32_t annotations_off_;       // annotations directory
  uint32_t class_data_off_;        // offset to class_data_item
  uint32_t static_values_off_;     // initial static field values
};
```

`class_data_item`（由 `class_data_off_` 指向）使用 LEB128 编码来存储：

- 静态字段的数量
- 实例字段的数量
- 直接方法（静态方法、私有方法、构造方法）的数量
- 虚拟方法的数量
- 每个字段：字段索引增量和访问标志
- 每个方法：方法索引增量、访问标志和代码偏移量

### 18.2.5 CodeItem —— 方法字节码

`CodeItem` 结构体包含方法的实际 DEX 字节码。在标准 DEX 格式中，它包括：

- `registers_size` —— 使用的寄存器数量
- `ins_size` —— 传入参数寄存器的数量
- `outs_size` —— 传出参数寄存器的数量
- `tries_size` —— try/catch 块的数量
- `debug_info_off` —— 指向调试信息的偏移量
- `insns_size` —— 16 位代码单元的数量
- `insns[]` —— 字节码指令
- 如果 `tries_size > 0`，则包含 Try 条目和异常处理器数据

### 18.2.6 映射条目类型

DEX 文件末尾的映射列表（map list）提供了一个类型化的目录。映射条目类型码定义在 `art/libdexfile/dex/dex_file.h`（第 190-211 行）中：

```
enum MapItemType : uint16_t {
  kDexTypeHeaderItem               = 0x0000,
  kDexTypeStringIdItem             = 0x0001,
  kDexTypeTypeIdItem               = 0x0002,
  kDexTypeProtoIdItem              = 0x0003,
  kDexTypeFieldIdItem              = 0x0004,
  kDexTypeMethodIdItem             = 0x0005,
  kDexTypeClassDefItem             = 0x0006,
  kDexTypeCallSiteIdItem           = 0x0007,
  kDexTypeMethodHandleItem         = 0x0008,
  kDexTypeMapList                  = 0x1000,
  kDexTypeTypeList                 = 0x1001,
  kDexTypeAnnotationSetRefList     = 0x1002,
  kDexTypeAnnotationSetItem        = 0x1003,
  kDexTypeClassDataItem            = 0x2000,
  kDexTypeCodeItem                 = 0x2001,
  kDexTypeStringDataItem           = 0x2002,
  kDexTypeDebugInfoItem            = 0x2003,
  kDexTypeAnnotationItem           = 0x2004,
  kDexTypeEncodedArrayItem         = 0x2005,
  kDexTypeAnnotationsDirectoryItem = 0x2006,
  kDexTypeHiddenapiClassData       = 0xF000,
};
```

### 18.2.7 类型描述符

DEX 类型描述符遵循 JNI 约定：

| 描述符 | 类型 |
|-----------|------|
| `V` | void |
| `Z` | boolean |
| `B` | byte |
| `S` | short |
| `C` | char |
| `I` | int |
| `J` | long |
| `F` | float |
| `D` | double |
| `Ljava/lang/String;` | 对象引用 |
| `[I` | int 数组 |
| `[[Ljava/lang/Object;` | 二维 Object 数组 |

### 18.2.8 隐藏 API 数据

自 Android P 起，DEX 格式包含一个 `HiddenapiClassData` 节（`art/libdexfile/dex/dex_file_structs.h`，第 274 行），它为每个字段和方法打上隐藏 API 限制标志。这支持“灰名单（greylist）”和“黑名单（blacklist）”策略的执行，阻止应用访问内部平台 API。

### 18.2.9 方法句柄与调用点条目

DEX 版本 38+ 通过以下方式增加了对 `invokedynamic` 的支持：

- **MethodHandleItem**（第 179 行） —— 引用静态/实例 getter、setter 和方法调用器
- **CallSiteIdItem**（第 189 行） —— 引用用于动态调用的引导方法

这些对于 Lambda 表达式及其他基于 `invokedynamic` 的特性至关重要。

### 18.2.10 DEX 字节码指令

DEX 字节码使用 16 位指令单元。指令编码为 1 到 5 个 16 位字。第一个字的低 8 位始终包含操作码。操作码空间大约包含 256 条指令，分为以下几类：

#### 移动指令
```
00: nop
01: move vA, vB               (4-bit registers)
02: move/from16 vAA, vBBBB    (8-bit and 16-bit registers)
03: move/16 vAAAA, vBBBB      (16-bit registers)
04: move-wide vA, vB          (wide move, 64-bit)
07: move-object vA, vB        (object reference move)
0a: move-result vAA           (captures return value)
0b: move-result-wide vAA
0c: move-result-object vAA
0d: move-exception vAA        (captures exception in catch)
```

#### 返回指令
```
0e: return-void
0f: return vAA
10: return-wide vAA
11: return-object vAA
```

#### 常量指令
```
12: const/4 vA, #+B           (4-bit constant)
13: const/16 vAA, #+BBBB      (16-bit constant)
14: const vAA, #+BBBBBBBB     (32-bit constant)
15: const/high16 vAA, #+BBBB0000
18: const-wide vAA, #+BBBBBBBBBBBBBBBB  (64-bit constant)
1a: const-string vAA, string@BBBB
1c: const-class vAA, type@BBBB
```

#### 实例与静态操作
```
52-58: iget, iget-wide, iget-object, iget-boolean, ...
59-5f: iput, iput-wide, iput-object, iput-boolean, ...
60-66: sget, sget-wide, sget-object, sget-boolean, ...
67-6d: sput, sput-wide, sput-object, sput-boolean, ...
```

#### 调用指令
```
6e: invoke-virtual {vC..vG}, method@BBBB
6f: invoke-super {vC..vG}, method@BBBB
70: invoke-direct {vC..vG}, method@BBBB
71: invoke-static {vC..vG}, method@BBBB
72: invoke-interface {vC..vG}, method@BBBB
74: invoke-virtual/range {vCCCC..vNNNN}, method@BBBB
```

#### 算术与逻辑
```
90-af: add, sub, mul, div, rem, and, or, xor, shl, shr, ushr
       (for int, long, float, double variants)
b0-cf: add/2addr, sub/2addr, mul/2addr, ...
       (2-address form: vA = vA op vB)
d0-d7: add-int/lit16, rsub-int, mul-int/lit16, ...
       (immediate operand forms)
```

#### 比较与分支
```
2d-31: cmpl-float, cmpg-float, cmpl-double, cmpg-double, cmp-long
32-37: if-eq, if-ne, if-lt, if-ge, if-gt, if-le
38-3d: if-eqz, if-nez, if-ltz, if-gez, if-gtz, if-lez
28-2a: goto, goto/16, goto/32
2b: packed-switch
2c: sparse-switch
```

#### 数组操作
```
44-4a: aget, aget-wide, aget-object, aget-boolean, ...
4b-51: aput, aput-wide, aput-object, aput-boolean, ...
21: array-length vA, vB
23: new-array vA, vB, type@CCCC
24: filled-new-array {vC..vG}, type@BBBB
```

#### 对象操作
```
1f: check-cast vAA, type@BBBB
20: instance-of vA, vB, type@CCCC
22: new-instance vAA, type@BBBB
27: throw vAA
```

每条指令都操作 DEX 虚拟寄存器（编号从 0 到 `registers_size - 1`）。最后的 `ins_size` 个寄存器是方法的传入参数。

### 18.2.11 MUTF-8 字符串编码

DEX 文件使用修改版 UTF-8（MUTF-8）进行字符串编码，与标准 UTF-8 有两个不同点：

1.  **空字符**（U+0000）编码为两字节 `0xC0 0x80`，而非单个零字节。这使得可以使用 C 风格的空终止字符串处理。
2.  **补充字符**（U+10000 及以上）编码为两个三字节序列，表示一个 UTF-16 代理对，而非一个四字节的 UTF-8 序列。

DEX 文件中的字符串数据前有一个 ULEB128 编码的长度（表示 UTF-16 代码单元的数量，而非字节数），后跟一个空终止符。

### 18.2.12 LEB128 编码

DEX 格式广泛使用 LEB128（Little-Endian Base 128）编码来表示可变长度整数。这为小数值节省了空间：

- **ULEB128**（无符号）：每个字节使用 7 位数据位和 1 位连续位。0-127 的值占 1 字节，128-16383 占 2 字节，以此类推。
- **SLEB128**（有符号）：类似，但带有符号扩展。
- **ULEB128p1**：对 value+1 进行 ULEB128 编码，用于经常为零（默认或“无值”情况）的值。

LEB128 用于：

- 类数据条目（字段/方法计数和增量）
- 调试信息
- 注解编码
- 隐藏 API 标志

### 18.2.13 注解

DEX 格式支持三个可见性级别的 Java 注解（定义在 `art/libdexfile/dex/dex_file.h`，第 231-235 行）：

```
enum class DexVisibility : uint8_t {
  kBuild         = 0x00,  // visible at build time only
  kRuntime       = 0x01,  // visible at runtime via reflection
  kSystem        = 0x02,  // visible to the runtime system only
};
```

注解数据按如下方式组织：

1.  **AnnotationsDirectoryItem** —— 每个类的所有注解目录：
    ```
   struct AnnotationsDirectoryItem {
     uint32_t class_annotations_off_;
     uint32_t fields_size_;
     uint32_t methods_size_;
     uint32_t parameters_size_;
   };
   ```

2.  **AnnotationSetItem** —— 针对单个目标（类、字段、方法或参数）的一组注解。

3.  **AnnotationItem** —— 单个注解，包含可见性标志和编码后的注解数据。

注解数据使用带类型码的标记编码方案：

```
// art/libdexfile/dex/dex_file.h, lines 237-255
kDexAnnotationByte          = 0x00,
kDexAnnotationShort         = 0x02,
kDexAnnotationChar          = 0x03,
kDexAnnotationInt           = 0x04,
kDexAnnotationLong          = 0x06,
kDexAnnotationFloat         = 0x10,
kDexAnnotationDouble        = 0x11,
kDexAnnotationString        = 0x17,
kDexAnnotationType          = 0x18,
kDexAnnotationField         = 0x19,
kDexAnnotationMethod        = 0x1a,
kDexAnnotationEnum          = 0x1b,
kDexAnnotationArray         = 0x1c,
kDexAnnotationAnnotation    = 0x1d,
kDexAnnotationNull          = 0x1e,
kDexAnnotationBoolean       = 0x1f,
```

### 18.2.14 调试信息

DEX 的调试信息节包含用于源码级调试的信息：

- **行号表** —— 将字节码偏移量映射到源码行号。采用紧凑的类似字节码的编码，使用操作码来推进行号和程序计数器（PC）。
- **局部变量表** —— 记录每个方法的局部变量的名称、类型和作用域。

调试信息是可选的，可以在发布版本中移除以减小 DEX 文件大小。调试信息字节码包括：

```
DBG_END_SEQUENCE       = 0x00  // End of debug info
DBG_ADVANCE_PC         = 0x01  // Advance PC, no line change
DBG_ADVANCE_LINE       = 0x02  // Advance line, no PC change
DBG_START_LOCAL        = 0x03  // Start of local variable scope
DBG_START_LOCAL_EXTENDED = 0x04  // With type signature
DBG_END_LOCAL          = 0x05  // End of local variable scope
DBG_RESTART_LOCAL      = 0x06  // Restart a previously ended local
DBG_SET_PROLOGUE_END   = 0x07  // Mark end of method prologue
DBG_SET_EPILOGUE_BEGIN = 0x08  // Mark start of method epilogue
DBG_SET_FILE           = 0x09  // Set source file name
// 0x0a-0xff: Special opcodes encoding line + PC advancement
```

### 18.2.15 DEX 文件示例演示

为了说明完整的 DEX 文件结构，考虑一个简单的类：

```java
package com.example;

public class Hello {
    private String message;

    public Hello(String msg) {
        this.message = msg;
    }

    public String getMessage() {
        return message;
    }

    public static void main(String[] args) {
        Hello h = new Hello("world");
        System.out.println(h.getMessage());
    }
}
```

这将生成一个 DEX 文件，大致包含：

- **字符串池**：15-20 个条目，包括 "com/example/Hello"、"Ljava/lang/String;"、"getMessage"、"main"、"message"、"\<init\>"、"world"、"Ljava/io/PrintStream;"、"println" 等。
- **类型池**：5-8 个条目，包括 `Lcom/example/Hello;`、`Ljava/lang/String;`、`Ljava/lang/Object;`、`[Ljava/lang/String;`、`Ljava/io/PrintStream;`、`Ljava/lang/System;`、`V`（void）。
- **原型池**：3-4 个条目，用于方法签名，如 `(Ljava/lang/String;)V`、`()Ljava/lang/String;`、`([Ljava/lang/String;)V`。
- **字段池**：2 个以上条目，用于 `Hello.message` 和 `System.out`。
- **方法池**：5 个以上条目，用于 `Hello.<init>`、`Hello.getMessage`、`Hello.main`、`Object.<init>`、`PrintStream.println`。
- **类定义**：1 个条目，用于 `com.example.Hello`。
- **代码项**：3 个条目，对应 Hello 的三个方法。

### 18.2.16 标准 DEX 与容器 DEX

ART 曾支持两种磁盘上的 DEX 变体——传统的标准 DEX 和内部的*紧凑 DEX* (`CompactDexFile`)，后者重新编码代码项和调试信息以缩小 VDEX 文件。紧凑 DEX 已移除；源码树中仅剩的 `DexFile` 子类是 `StandardDexFile`（`art/libdexfile/dex/standard_dex_file.h`）。紧凑 DEX 曾经承担的节省空间角色现已由 DEX *容器*格式（V41，第 18.2.1 节）承担：多个逻辑 DEX 文件共享一个映射的二进制块，未更改的共享数据（字符串、类型列表、调试信息）只布署一次，而非每个 DEX 一份。由于容器是标准格式本身的属性，ART 不再需要单独的紧凑子类——单个 `StandardDexFile` 实例就可以是容器入口，加载器通过 `HasDexContainer()` 和 `IsDexContainerLastEntry()` 来区分入口。

### 18.2.17 DEX 文件验证

`DexFileVerifier` 在加载过程中对 DEX 文件进行验证：

- 魔数和版本检查
- 校验和验证（adler32）
- 节偏移量和大小边界检查
- 字符串数据编码验证（MUTF-8）
- 类定义排序（自版本 37 起强制要求）
- 交叉引用一致性（类型/字段/方法引用）
- 代码项验证（寄存器计数、处理器偏移量）

验证对于安全至关重要 —— 格式错误的 DEX 文件可能导致运行时崩溃或启用代码执行漏洞。

### 18.2.18 DexFile 类 API

`DexFile` 类（`art/libdexfile/dex/dex_file.h`，第 110 行）提供了访问 DEX 文件内容的主要 API：

```
// art/libdexfile/dex/dex_file.h (selected API)
class DexFile {
 public:
  static constexpr size_t kDexMagicSize = 4;
  static constexpr size_t kDexVersionLen = 4;
  static constexpr uint32_t kDexContainerVersion = 41;
  static constexpr size_t kSha1DigestSize = 20;
  static constexpr uint32_t kDexEndianConstant = 0x12345678;
  static constexpr uint16_t kDexNoIndex16 = 0xFFFF;
  static constexpr uint32_t kDexNoIndex32 = 0xFFFFFFFF;
  ...
};
```

关键操作：

- `GetStringData()` —— 获取某个字符串的原始 MUTF-8 字节
- `GetTypeDescriptor()` —— 获取某个类型的描述符字符串
- `GetMethodDeclaringClassDescriptor()` —— 获取方法的声明类
- `FindClassDef()` —— 根据给定的类型描述符查找 ClassDef
- `GetCodeItem()` —— 获取某个方法的字节码
- `GetProtoParameters()` —— 获取方法原型的参数类型

---
## 18.3 编译：dex2oat

`dex2oat` 是一种预编译（ahead-of-time，AOT）编译器，负责将 DEX 字节码转换为原生机器码。它会在应用安装时、后台优化（“bg-dexopt”）期间以及设备启动时为引导类路径（boot classpath）执行编译工作。

源码位于：`art/dex2oat/`（共 7 个子目录），主入口位于
`art/dex2oat/dex2oat.cc`。

### 18.3.1 架构

```mermaid
flowchart TD
    A["dex2oat\n(art/dex2oat/dex2oat.cc)"] --> B["CompilerDriver\n(art/dex2oat/driver/)"]
    B --> C["ClassLinker\n(verify classes)"]
    B --> D["Optimizing Compiler\n(art/compiler/optimizing/)"]
    D --> E["HGraph\n(IR builder)"]
    E --> F["Optimization Passes"]
    F --> G["Code Generator\n(per-ISA)"]
    G --> H["OatWriter\n(art/dex2oat/linker/)"]
    H --> I["ELF Writer"]
    I --> J[".oat file"]
    B --> K["VerifierDeps"]
    K --> L[".vdex file"]
    B --> M["ImageWriter\n(boot image only)"]
    M --> N[".art file"]
```

### 18.3.2 dex2oat 入口点

`dex2oat` 二进制文件的 main 函数会调用 `Dex2Oat` 类，该类负责编排整个编译流水线。主源文件（`art/dex2oat/dex2oat.cc`）较为庞大，超过 2000 行。

返回码定义在第 114 行：

```
// art/dex2oat/dex2oat.cc, lines 114-118
enum class ReturnCode : int {
  kNoFailure = 0,
  kOther = 1,
  kCreateRuntime = 2,
};
```

### 18.3.3 编译器过滤器（Compiler Filter）

编译器过滤器控制 `dex2oat` 执行多少编译工作。它们定义在
`art/libartbase/base/compiler_filter.h` 中：

```
// art/libartbase/base/compiler_filter.h, lines 34-43
enum Filter {
  kAssumeVerified,    // Skip verification, mark all verified
  kVerify,            // Only verify classes (no compilation)
  kSpaceProfile,      // Minimize space, guided by profile
  kSpace,             // Minimize space
  kSpeedProfile,      // Maximize speed, guided by profile
  kSpeed,             // Maximize speed (compile everything)
  kEverythingProfile, // Compile everything possible, per profile
  kEverything,        // Compile absolutely everything
};
```

默认过滤器为 `kSpeed`：

```
static const Filter kDefaultCompilerFilter = kSpeed;
```

实际上，Android 包管理器对大多数应用安装采用 `speed-profile`，对于非常大的应用会回退到 `verify`：

```
// art/dex2oat/dex2oat.cc, line 129
static constexpr CompilerFilter::Filter kLargeAppFilter = CompilerFilter::kVerify;
```

### 18.3.4 基于配置文件的编译（speed-profile）

`speed-profile` 过滤器在生产设备上最为常见。其工作流程如下：

1. **收集配置文件（Profile）** -- 应用执行期间，JIT 会记录哪些方法为热点（调用频繁）、哪些类在启动时被使用以及哪些方法使用了内联缓存（inline cache）。这些数据持久化到
   `/data/misc/profiles/cur/<user>/<package>/primary.prof`。

2. **合并配置文件** -- `profman` 工具（`art/profman/`）将当前配置文件与参考配置文件合并。

3. **选择性编译** -- `dex2oat --compiler-filter=speed-profile` 读取合并后的配置文件，仅 AOT 编译标记为热点的方法。其他方法仍保持 DEX 形式，在运行时进行解释或 JIT 编译。

4. **启动优化** -- 在启动过程中使用的类会被预初始化到应用映像（`.art` 文件）中，从而减少类加载开销。

### 18.3.5 引导映像编译

引导映像（Boot Image）包含核心平台类（`java.lang.*`、`android.*` 等）的预编译代码。它在设备编译时或 OTA 更新后由 `odrefresh` 编译（参见第 18.8 节）。

每个指令集架构（ISA）的引导映像包含三种文件类型：

| 文件 | 内容 |
|------|---------|
| `boot.art` | 堆映像：预初始化的类对象、驻留字符串 |
| `boot.oat` | 引导类路径方法编译后的原生代码 |
| `boot.vdex` | 已验证的 DEX 数据及验证器依赖项 |

引导映像是只读的，通过内存映射（memory-mapped）方式使用，并通过 Zygote 的 fork 模型跨所有进程共享。

### 18.3.6 输出文件格式

#### OAT 文件

OAT 文件是一个 ELF 格式的共享库，包含编译后的原生代码。其头部定义在 `art/runtime/oat/oat.h` 中：

```
// art/runtime/oat/oat.h, lines 47-51
class PACKED(4) OatHeader {
 public:
  static constexpr std::array<uint8_t, 4> kOatMagic { { 'o', 'a', 't', '\n' } };
  static constexpr std::array<uint8_t, 4> kOatVersion{{'2', '7', '5', '\0'}};
  ...
};
```

OAT 头部存储了键值对元数据，包括：

- `compiler-filter` -- 编译时使用的过滤器
- `bootclasspath` -- 编译时的引导类路径
- `bootclasspath-checksums` -- 用于失效检查的校验和
- `dex2oat-cmdline` -- 编译时使用的完整命令行
- `compilation-reason` -- 触发编译的原因
- `concurrent-copying` -- 编译时的 GC 配置

跳板存根（Trampoline Stub）定义为 `StubType` 枚举值（位于 `art/runtime/oat/oat.h` 第 35-43 行）：

```
enum class StubType {
  kJNIDlsymLookupTrampoline,
  kJNIDlsymLookupCriticalTrampoline,
  kQuickGenericJNITrampoline,
  kQuickIMTConflictTrampoline,
  kQuickResolutionTrampoline,
  kQuickToInterpreterBridge,
  kNterpTrampoline,
};
```

#### VDEX 文件

VDEX 文件存储已验证的 DEX 数据和验证器依赖项。其格式在 `art/runtime/vdex_file.h`（第 47-78 行）中描述：

```
// File format:
//   VdexFileHeader
//   VdexSectionHeader[kNumberOfSections]
//
//   Checksum section:     VdexChecksum[D]
//   Dex section:          DEX[0] ... DEX[D-1]
//   VerifierDeps section: verification dependencies
//   TypeLookupTable:      fast type lookup data
```

VDEX 的各个区段（Section）枚举如下：

```
// art/runtime/vdex_file.h, lines 80-86
enum VdexSection : uint32_t {
  kChecksumSection = 0,
  kDexFileSection = 1,
  kVerifierDepsSection = 2,
  kTypeLookupTableSection = 3,
  kNumberOfSections = 4,
};
```

VDEX 文件能够加速重新验证：如果验证器依赖项未发生改变，ART 可以跳过对类的重新验证，直接使用存储的验证结果。

### 18.3.7 编译流水线内部机制

`dex2oat` 编译流水线按照以下步骤执行：

1. **解析参数** -- 处理 `--dex-file`、`--oat-file`、`--compiler-filter`、`--instruction-set`、配置文件路径等。
2. **创建运行时** -- 启动一个精简的 ART 运行时，不包含 JIT，使用最小堆，并装配 AOT 编译器回调。
3. **打开 DEX 文件** -- 从 APK 或独立 DEX 文件中加载输入 DEX 文件。
4. **验证类** -- 使用验证器检查字节码的正确性。将验证器依赖关系记录到 `VerifierDeps` 结构中。
5. **编译方法** -- 对于符合编译器过滤器的方法，调用优化编译器（Optimizing Compiler）生成原生代码。
6. **写入输出** -- `OatWriter` 生成 `.oat` ELF 文件、`.vdex` 文件，并可选地生成 `.art` 映像文件。

### 18.3.8 CompilerDriver

`CompilerDriver`（`art/dex2oat/driver/compiler_driver.h`）负责编排输入 DEX 文件中所有方法的编译工作。其管理职责包括：

1. **并行性** -- 使用线程池在多个 CPU 核心上并发编译多个方法。
2. **类解析** -- 解析编译所需的类。
3. **方法编译调度** -- 根据编译器过滤器和配置文件数据决定哪些方法需要编译。
4. **验证** -- 在编译前驱动类验证器。
5. **事务支持** -- 跟踪 AOT 编译期间类初始化产生的副作用，以便回滚。

#### CompilerOptions

`CompilerOptions`（`art/dex2oat/driver/compiler_options.h`）用于配置编译行为：

- **指令集** -- 目标 ISA（ARM、ARM64、x86、x86-64、RISC-V 64）
- **指令集特性** -- CPU 特性（ARM 上的 NEON；x86 上的 SSSE3 / SSE4.1 / SSE4.2 / AVX / AVX2 / POPCNT）。对于 x86，这些特性由 `X86InstructionSetFeatures::FromVariant()`（位于 `art/runtime/arch/x86/instruction_set_features_x86.cc`）根据命名的 CPU 变种派生；Android 17 新增了 `pantherlake` 变种（参见 18.11 节），该变种与 `kabylake` 和 `alderlake` 一样启用了 AVX2。
- **编译器过滤器** -- 指定编译的内容
- **配置文件** -- 用于 PGO 的配置文件路径
- **可调试** -- 是否生成可调试代码
- **内联最大代码单元数** -- 可内联方法的最大大小
- **线程数** -- 编译并行度

### 18.3.9 用于 AOT 的优化编译器

当 `dex2oat` 编译一个方法时，它会调用与 JIT 相同的优化编译器后端。关键区别在于 AOT 编译：

- 拥有更多的优化时间（没有交互式延迟约束）
- 可以应用更激进的优化
- 生成位置无关代码（用于重定位）
- 生成用于垃圾回收（GC）和反优化的栈映射（Stack Map）
- 解析和内联更积极（已知完整的类路径）

每个方法的编译流水线：

```mermaid
flowchart TD
    A["DEX bytecode"] --> B["HGraph Builder"]
    B --> C["SSA Construction"]
    C --> D["Type Propagation"]
    D --> E["Inlining"]
    E --> F["Constant Folding"]
    F --> G["Dead Code Elimination"]
    G --> H["Bounds Check Elimination"]
    H --> I["Code Sinking"]
    I --> J["Write Barrier Elimination"]
    J --> K["Register Allocation"]
    K --> L["Code Generation"]
    L --> M["Stack Map Generation"]
    M --> N["Compiled Method"]
```

### 18.3.10 链接器与映像写入器

编译完成后，`OatWriter`（`art/dex2oat/linker/oat_writer.h`）将编译后的方法组装成 ELF 格式的 OAT 文件。关键操作包括：

1. **方法排序** -- 对方法进行排序以提高代码局部性。
2. **重定位** -- 代码编译为位置无关的形式，在加载时进行重定位。
3. **去重** -- 相同的编译方法可以共享代码。
4. **BSS 区段** -- BSS（Block Started by Symbol，以符号开始的块）区段存储对引导映像对象的延迟解析引用。

`ImageWriter`（`art/dex2oat/linker/image_writer.h`）为引导映像和应用映像创建 `.art` 映像文件。其工作包括：

1. **计算映像布局** -- 确定哪些对象放入映像及其位置。
2. **初始化类** -- 在编译时运行类的静态初始化程序，以便将静态状态捕获到映像中。
3. **修正引用** -- 将对象引用修补为它们在映像空间中的地址。
4. **生成重定位信息** -- 记录加载时需要修补的字段。

### 18.3.11 编译期验证

`dex2oat` 在编译期间执行类验证。验证器会检查每个方法的字节码是否存在类型安全、寄存器一致性及访问控制违规等问题。

验证结果会记录在 `VerifierDeps` 结构体并存储于 VDEX 文件中。在运行时，如果验证器依赖项未发生改变，运行时可以跳过重新验证——这是一项显著的启动优化。

验证依赖项包括：

- 假定可赋值给其他类型的类型
- 假定不可赋值的类型
- 验证期间解析的类
- 验证期间解析的字段类型
- 验证期间解析的方法签名

### 18.3.12 事务模式

在引导映像编译期间，`dex2oat` 会运行类的静态初始化器（`<clinit>`）以便将初始化后的状态捕获到映像中。然而，某些初始化器可能产生在编译时不应出现的副作用（例如访问网络、写入文件）。事务机制（`art/dex2oat/transaction.h`）提供了回滚能力：

1. 记录类初始化期间堆上发生的所有修改。
2. 如果初始化失败或被认为不安全，事务将被回滚，堆将恢复到初始化之前的状态。
3. 如果初始化成功，事务将被提交，初始化后的状态被捕获到映像中。

```
// art/dex2oat/transaction.h (purpose)
// Track all changes that happen during class initialization in AOT
// compilation so they can be rolled back if needed.
```

### 18.3.13 AOT 类链接器

`AotClassLinker`（`art/dex2oat/aot_class_linker.h`）对标准的 `ClassLinker` 进行了扩展，增加了面向 AOT 的行为：

- 阻止类初始化的副作用泄露到编译器之外
- 跟踪哪些类在编译时被成功初始化
- 管理事务系统以实现安全的类初始化
- 记录运行时可以假定已预初始化的类

### 18.3.14 SDK 检查器

SDK 检查器（`art/dex2oat/sdk_checker.h`）用于验证编译后的代码未使用目标 SDK 版本中不可用的 API。这对于引导映像编译尤其重要，因为编译后的代码必须与设备的 SDK 级别兼容。

### 18.3.15 dex2oat 参数处理

`dex2oat` 接受一组全面的命令行参数。其中最重要的包括：

| 参数 | 用途 |
|----------|---------|
| `--dex-file=<path>` | 输入 DEX 文件或 APK |
| `--dex-fd=<fd>` | 输入 DEX 文件描述符 |
| `--zip-fd=<fd>` | 输入 ZIP 文件描述符 |
| `--zip-location=<path>` | 预期的 ZIP 位置 |
| `--oat-file=<path>` | 输出 OAT 文件路径 |
| `--oat-fd=<fd>` | 输出 OAT 文件描述符 |
| `--compiler-filter=<filter>` | 编译级别 |
| `--instruction-set=<isa>` | 目标指令集架构 |
| `--instruction-set-features=<features>` | CPU 特性 |
| `--profile-file=<path>` | 用于 PGO 的配置文件 |
| `--profile-file-fd=<fd>` | 配置文件文件描述符 |
| `--boot-image=<path>` | 引导映像位置 |
| `--image=<path>` | 输出映像文件（用于引导映像） |
| `--app-image-file=<path>` | 输出应用映像 |
| `--class-loader-context=<context>` | 类加载器层次结构 |
| `--compiler-backend=<backend>` | 编译器后端（Optimizing） |
| `--threads=<n>` | 编译线程数 |
| `--cpu-set=<cpus>` | 为编译设置的 CPU 亲和性 |
| `--swap-file=<path>` | 用于低内存设备的交换文件 |
| `--runtime-arg <arg>` | 向运行时传递参数 |
| `--debuggable` | 生成可调试代码 |
| `--compilation-reason=<reason>` | 触发编译的原因 |

参数解析器根据声明式选项定义格式从 `art/dex2oat/dex2oat_options.def` 生成。

### 18.3.16 OAT 文件结构（详细）

OAT 文件是一个 ELF 共享库，结构如下：

```mermaid
block-beta
    columns 1
    A["ELF Header"]
    B["Program Headers"]
    C[".rodata section\n(OAT header + key-value store)"]
    D[".rodata section (cont.)\n(OAT DEX file headers)"]
    E[".rodata section (cont.)\n(Method offsets, class offsets)"]
    F[".text section\n(Compiled code for all methods)"]
    G[".text section (cont.)\n(Trampoline stubs)"]
    H[".bss section\n(Lazily-resolved references)"]
    I[".data.bimg.rel.ro section\n(Boot image relocations)"]
    J["Symbol Table"]
    K["Section Headers"]
```

在 `.text` 节区（Section）内部，方法按 DEX 文件和类组织。每个已编译的方法都包含：

- 代码前的 `OatQuickMethodHeader` 标头
- 原生代码本身
- 追加在代码之后的栈映射（Stack Map，用于 GC 和反优化）

`OatQuickMethodHeader` 包含：

- 代码大小
- 帧大小
- 核心寄存器和浮点寄存器的保存掩码（spill mask）
- VMAP 表偏移量（用于栈回溯）

### 18.3.17 多映像编译

对于引导映像，`dex2oat` 会编译多个 DEX 文件，生成一组协同的输出文件。引导映像被拆分为多个组件：

1. **核心映像**（`boot.art/oat/vdex`） -- 包含来自 `core-oj.jar`、`core-libart.jar` 等的核心 Java 类。
2. **框架扩展**（`boot-framework.art/oat/vdex`） -- 包含 Android 框架类。
3. **Mainline（主线）扩展** -- 包含来自 Mainline 模块的类。

每个组件可以引用前序组件中的类，但不能引用后序组件中的类，从而形成分层的依赖结构。

### 18.3.18 看门狗（Watchdog）

`dex2oat` 包含一个看门狗线程，如果编译耗时过长，它将终止进程。默认超时时间为 9 分 30 秒（略短于 PackageManagerService 的 10 分钟看门狗）：

```
// art/dex2oat/dex2oat.cc, lines 337-350
static constexpr int64_t kWatchdogSlowdownFactor = kIsDebugBuild ? 5U : 1U;
static constexpr int64_t kWatchDogTimeoutSeconds =
    kWatchdogSlowdownFactor * (9 * 60 + 30);
```

### 18.3.19 交换文件

对于 RAM 有限的设备，`dex2oat` 可以使用交换文件来降低峰值内存使用。交换阈值由以下配置决定：

```
// art/dex2oat/dex2oat.cc, lines 125-126
static constexpr size_t kDefaultMinDexFilesForSwap = 2;
static constexpr size_t kDefaultMinDexFileCumulativeSizeForSwap = 20 * MB;
```

---
## 18.4 JIT 编译器

JIT（Just-In-Time，即时）编译器在运行时将频繁执行的 DEX 字节码方法编译为本机机器码。与在安装时运行的 `dex2oat` 不同，JIT 在执行期间于应用进程内运行。

源代码：`art/runtime/jit/`（前端）和 `art/compiler/`（后端）。

### 18.4.1 JIT 架构

```mermaid
flowchart TD
    A["Method Invocation"] --> B{"Hotness\nCounter"}
    B -->|"Below threshold"| C["Nterp Interpreter\n(collect profile)"]
    B -->|"Warmup threshold"| D["Baseline JIT\n(CompilationKind::kBaseline)"]
    B -->|"Optimize threshold"| E["Optimized JIT\n(CompilationKind::kOptimized)"]
    B -->|"OSR candidate"| F["On-Stack Replacement\n(CompilationKind::kOsr)"]
    D --> G["JIT Code Cache"]
    E --> G
    F --> G
    C -->|"Profile data"| H["Profile Saver\n(.prof file)"]
    H -->|"bg-dexopt"| I["dex2oat\n(speed-profile)"]
```

### 18.4.2 Jit 类

`Jit` 类（`art/runtime/jit/jit.h`，第 189 行）管理 JIT 子系统：

```
// art/runtime/jit/jit.h, lines 189-197
class Jit {
 public:
  static constexpr int16_t kJitRecheckOSRThreshold = 101;

  virtual ~Jit();
  static std::unique_ptr<Jit> Create(JitCodeCache* code_cache, JitOptions* options);

  bool CompileMethod(ArtMethod* method, Thread* self,
                     CompilationKind compilation_kind, bool prejit);
  ...
};
```

### 18.4.3 方法分析（Profiling）与热度（Hotness）

每个 `ArtMethod` 都拥有一个 `hotness_count_` 字段，每次方法被解释执行时该字段递减。当计数达到特定阈值时，JIT 采取行动：

- **预热阈值（Warmup threshold）**——方法已被调用足够多次，值得进行基线编译。由 `JitOptions::GetWarmupThreshold()` 控制。
- **优化阈值（Optimize threshold）**——方法足够热，可以执行全优化。由 `JitOptions::GetOptimizeThreshold()` 控制。

`Jit::AddSamples()` 方法（第 269 行）是热点检测入口点：

```
// art/runtime/jit/jit.h, lines 269-270
ALWAYS_INLINE void AddSamples(Thread* self, ArtMethod* method)
    REQUIRES_SHARED(Locks::mutator_lock_);
```

特殊常量控制 JIT 行为：

```
// art/runtime/jit/jit.h, lines 63-68
static constexpr int16_t kJitCheckForOSR = -1;
static constexpr int16_t kJitHotnessDisabled = -2;
static constexpr int16_t kFastCompilerFrequencyCheck = 1024;
```

### 18.4.4 JIT 线程池

JIT 使用一个自定义线程池（`JitThreadPool`，第 120 行），按编译类型对编译任务划分优先级。它维护四个独立的队列：

```
// art/runtime/jit/jit.h, lines 167-172
std::deque<ArtMethod*> osr_queue_;       // On-Stack Replacement
std::deque<ArtMethod*> fast_queue_;      // Pattern-matched fast compilations
std::deque<ArtMethod*> baseline_queue_;  // Non-optimizing baseline
std::deque<ArtMethod*> optimized_queue_; // Full optimization
```

`TryGetTaskLocked()` 首先处理通用任务队列，然后按 OSR > 快速 > 基线 > 优化的顺序遍历按类型分类的编译队列。在这些按类型分类的队列中，OSR 优先被处理，因为用户正活跃地在一个热循环中等待；但挂起的通用任务（例如 zygote 验证任务）总是会抢占，即使是一个 OSR 编译任务。

每个队列还有一个对应的集合，用于防止重复入队：

```
// art/runtime/jit/jit.h, lines 177-180
std::set<ArtMethod*> osr_enqueued_methods_;
std::set<ArtMethod*> fast_enqueued_methods_;
std::set<ArtMethod*> baseline_enqueued_methods_;
std::set<ArtMethod*> optimized_enqueued_methods_;
```

### 18.4.5 JIT 编译器接口

JIT 前端通过抽象的 `JitCompilerInterface`（`art/runtime/jit/jit.h`，第 72 行）与编译器通信：

```
// art/runtime/jit/jit.h, lines 72-90
class JitCompilerInterface {
 public:
  virtual ~JitCompilerInterface() {}
  virtual bool CompileMethod(
      Thread* self, JitMemoryRegion* region, ArtMethod* method,
      CompilationKind compilation_kind) = 0;
  virtual void TypesLoaded(mirror::Class**, size_t count) = 0;
  virtual bool GenerateDebugInfo() = 0;
  virtual void ParseCompilerOptions() = 0;
  virtual bool IsBaselineCompiler() const = 0;
  virtual void SetDebuggableCompilerOption(bool value) = 0;
  virtual uint32_t GetInlineMaxCodeUnits() const = 0;
  ...
};
```

### 18.4.6 编译流程

当方法变热时，`Jit::CompileMethodInternal()` 被调用（`art/runtime/jit/jit.cc`，第 157 行）：

```
// art/runtime/jit/jit.cc, lines 157-161
bool Jit::CompileMethodInternal(ArtMethod* method,
                                Thread* self,
                                CompilationKind compilation_kind,
                                bool prejit) {
  DCHECK(Runtime::Current()->UseJitCompilation());
  DCHECK(!method->IsRuntimeMethod());
  ...
```

编译在以下情况被拒绝：

- 该方法有活跃断点（第 185 行）
- 该方法不可编译（例如，因类重定义而作废，第 192 行）
- 该方法是代理方法
- 该方法被标记为预编译，而此次不是预编译请求（第 170 行）

### 18.4.7 模式匹配

ART 为简单方法引入了一条快速路径——"小型模式匹配器"（`art/runtime/jit/small_pattern_matcher.h`）。对于 ARM/ARM64 上匹配已知模式的方法（例如，简单的获取器、设置器、直接返回），JIT 可以直接安装预编写的本机桩码，而无需运行完整的编译器：

```
// art/runtime/jit/jit.cc, lines 138-154
bool Jit::TryPatternMatch(ArtMethod* method_to_compile,
                           CompilationKind compilation_kind) {
  if (kRuntimeISA == InstructionSet::kArm ||
      kRuntimeISA == InstructionSet::kArm64) {
    if (!Runtime::Current()->IsJavaDebuggable() && ...) {
      const void* pattern = SmallPatternMatcher::TryMatch(method_to_compile);
      if (pattern != nullptr) {
        VLOG(jit) << "Successfully pattern matched "
                  << method_to_compile->PrettyMethod();
        Runtime::Current()->GetInstrumentation()->UpdateMethodsCode(
            method_to_compile, pattern);
        return true;
      }
    }
  }
  return false;
}
```

### 18.4.8 栈上替换（OSR）

OSR 允许 JIT 在方法仍在执行时（通常在热循环内）用已编译代码替换解释执行的方法帧。`OsrData` 结构体（`art/runtime/jit/jit.h`，第 93 行）存储：

```
// art/runtime/jit/jit.h, lines 93-102
struct OsrData {
  const uint8_t* native_pc;  // native PC to jump to
  size_t frame_size;          // frame size of compiled code
  void* memory[0];            // dynamically allocated frame copy
};
```

OSR 检查使用质数间隔以避免混叠模式：

```
// art/runtime/jit/jit.h, line 192
static constexpr int16_t kJitRecheckOSRThreshold = 101;
```

### 18.4.9 JIT 代码缓存

`JitCodeCache`（`art/runtime/jit/jit_code_cache.h`）管理 JIT 编译代码的内存。它包含：

- **代码区域（Code region）**——可执行内存，存放已编译的本机代码
- **数据区域（Data region）**——非可执行内存，存放元数据、分析信息、根（roots）
- **位图（Bitmap）**——追踪哪些代码条目是活跃的（用于代码 GC）

代码缓存具有固定的最大容量（通常 64 MB），并可在空间不足时对过时的已编译代码进行垃圾收集。

### 18.4.10 分层编译

ART 实现了分层编译模型：

```mermaid
flowchart LR
    A["Nterp\nInterpreter"] -->|"warmup_threshold"| B["Baseline JIT\n(fast, no optimizations)"]
    B -->|"optimize_threshold"| C["Optimized JIT\n(inlining, etc.)"]
    C -->|"profile saved"| D["AOT\n(dex2oat speed-profile)"]
```

每一层以编译时间为代价提供逐步提升的性能：

| 层级 | 延迟 | 代码质量 | 性能分析数据采集 |
|------|------|-------------|-------------------|
| Nterp | 无 | 解释执行 | 是（计数器） |
| 基线 JIT | 低（毫秒级） | 基础本机代码 | 是（内联缓存） |
| 优化 JIT | 中（数十毫秒） | 优化的本机代码 | 否 |
| AOT | 高（秒级） | 完全优化 | 否 |

### 18.4.11 Zygote JIT 编译

在 Zygote 进程中，JIT 在开机早期预编译启动类路径方法。`ZygoteMap` 类（`art/runtime/jit/jit_code_cache.h`，第 109 行）管理一个共享内存区域，将方法映射到已编译代码：

```
// art/runtime/jit/jit_code_cache.h, lines 111-117
struct Entry {
  ArtMethod* method;
  const void* code_ptr;
};
```

Zygote 编译状态机追踪进度：

```
// art/runtime/jit/jit_code_cache.h, lines 95-100
enum class ZygoteCompilationState : uint8_t {
  kInProgress = 0,
  kDone = 1,
  kNotifiedOk = 2,
  kNotifiedFailure = 3,
};
```

编译完成后，Zygote 通知子进程它们可以通过共享内存（memfd）映射启动镜像方法代码。

### 18.4.12 优化编译器（The Optimizing Compiler）

优化编译器后端（`art/compiler/optimizing/`）通过以下步骤将 DEX 字节码转换为高度优化的本机代码：

1. **图构建（`builder.cc`）**——将 DEX 字节码转换为 HGraph 中间表示（IR）。
2. **SSA 构造（`ssa_builder.cc`）**——将 IR 转换为静态单赋值（SSA）形式。
3. **优化遍（Optimization Passes）**——施加一系列优化遍：
   - 常量折叠（`constant_folding.cc`）
   - 死代码消除（`dead_code_elimination.cc`）
   - 内联（`inliner.cc`）
   - 边界检查消除（`bounds_check_elimination.cc`）
   - 代码下沉（`code_sinking.cc`）
   - 写屏障消除（`write_barrier_elimination.cc`）
   - 寄存器分配（`register_allocator_linear_scan.cc`）
   - 还有更多（`art/compiler/optimizing/` 目录包含 100 多个源文件）
4. **代码生成（Code Generation）**——架构相关的代码生成器：
   - ARM32: `code_generator_arm_vixl.cc`
   - ARM64: `code_generator_arm64.cc`
   - x86: `code_generator_x86.cc`
   - x86-64: `code_generator_x86_64.cc`
   - RISC-V 64: `code_generator_riscv64.cc`
5. **栈映射生成（Stack Map Generation）**——生成栈映射用于 GC 根追踪和去优化。

### 18.4.13 优化编译器优化遍详解

优化编译器应用了许多优化遍。下面是对关键遍及其效果的更详细视图：

#### 内联（`inliner.cc`）

方法内联将方法调用替换为被调用方法的方法体。这消除了调用开销，并开启了进一步的优化（例如通过内联代码进行常量传播）。JIT 使用内联缓存来指导虚调用的内联决策——如果性能分析显示某个虚调用点几乎总是指向同一个具体类，内联器可以投机性地内联该实现并加上类型检查守卫。

#### 常量折叠（`constant_folding.cc`）

在编译时计算带有常量操作数的表达式。例如，`2 + 3` 变为 `5`。这会传播经过常量表达式链，有时会消除整个代码分支。

#### 死代码消除（`dead_code_elimination.cc`）

移除没有可观察效果的代码：

- 结果从未被使用的指令
- 始终采用或从不采用的分支（常量折叠后）
- 写入从未被读取的变量的存储操作

#### 边界检查消除（`bounds_check_elimination.cc`）

当编译器能够证明索引始终在边界内时，移除冗余的数组边界检查。这在循环中特别有效，因为循环变量被数组长度所界定。

#### 代码下沉（`code_sinking.cc`）

将指令移动到更靠近其结果被使用的位置，可能移入执行频率较低的路径。这减少了寄存器压力，并可以避免在公共路径上执行不必要的指令。

#### 写屏障消除（`write_barrier_elimination.cc`）

当编译器能证明写屏障不必要时，移除冗余的写屏障（引用写入的 GC 通知）。例如，对于尚未逃逸出分配线程的新分配对象的存储无需写屏障。

#### 构造函数围栏冗余消除

在编译器能证明为确保 Java 内存模型保证不需要内存围栏时，移除在对象构造后插入的冗余内存围栏。

#### 控制流简化（`control_flow_simplifier.cc`）

简化控制流图：

- 移除空块
- 合并只有单个后继或前驱的块
- 简化条件已知的条件分支

#### SSA 优化

SSA 构造之后，有几个优化遍利用 SSA 特性：

- **Phi 消除（Phi elimination）**——移除平凡的 Phi 节点
- **复制传播（Copy propagation）**——用原始值替换副本
- **全局值编号（GVN）**——识别并消除冗余计算

#### 寄存器分配（`register_allocator_linear_scan.cc`）

将 SSA 形式中无限的虚拟寄存器映射到有限的机器寄存器集。使用线性扫描分配法，在合理的编译时间内提供良好的代码质量。当寄存器耗尽时将值溢出到栈上。

#### 架构特定优化

每个代码生成器应用架构特定的优化：

- **ARM64**：NEON 向量化（128 位），配对加载/存储，条件选择
- **x86-64**：SIMD 向量化和寻址模式优化。向量宽度遵循检测到的特性——SSE4.1 下为 128 位 XMM，AVX2 可用时则为 256 位 YMM（`HLoopOptimization` 读取 `CodeGeneratorX86_64::GetSIMDRegisterWidth()`，当有 AVX2 时返回 `4 * kX86_64WordSize`）。Android 17 将 AVX2 代码生成扩展到 x86-64（参见 18.11 节）。
- **RISC-V 64**：扩展感知代码生成

### 18.4.14 入口点（Entrypoints）

入口点系统（`art/runtime/entrypoints/`）提供已编译代码（或解释器）与运行时服务之间的桥梁。入口点是存储在每线程表中的函数指针，已编译代码在无法内联处理的操作时调用它们。

关键入口点类别：

#### 快速入口点（`quick_entrypoints.h`）

```
// art/runtime/entrypoints/quick/quick_entrypoints.h (selected)
// Allocation entrypoints
void* artAllocObjectFromCodeResolved(mirror::Class*, Thread*);
void* artAllocObjectFromCodeInitialized(mirror::Class*, Thread*);
void* artAllocArrayResolved(mirror::Class*, int32_t, Thread*);

// Type check entrypoints
void artThrowClassCastExceptionForObject(mirror::Object*, mirror::Class*, Thread*);
uint32_t artInstanceOfFromCode(mirror::Object*, mirror::Class*);

// Lock entrypoints
void artLockObjectFromCode(mirror::Object*, Thread*);
void artUnlockObjectFromCode(mirror::Object*, Thread*);

// Field access entrypoints (for unresolved fields)
uint32_t artGetFieldFromCode(uint32_t, mirror::Object*, ArtMethod*, Thread*);
void artPutFieldFromCode(uint32_t, mirror::Object*, uint32_t, ArtMethod*, Thread*);

// Exception entrypoints
void artThrowNullPointerExceptionFromCode(Thread*);
void artThrowDivZeroFromCode(Thread*);
void artThrowStackOverflowFromCode(Thread*);
void artThrowArrayBoundsFromCode(int32_t, int32_t, Thread*);

// GC entrypoints
void artReadBarrierSlow(mirror::Object*, mirror::Object*, uint32_t);
```

#### 运行时汇编入口点（`runtime_asm_entrypoints.h`）

这些是架构特定的汇编桩码：

- `art_quick_resolution_trampoline`——解析未解析的方法并修补调用者的调用点。
- `art_quick_to_interpreter_bridge`——从已编译代码转换到解释器以处理未编译的方法。
- `art_quick_generic_jni_trampoline`——用于本机方法的通用 JNI 桥。
- `art_quick_imt_conflict_trampoline`——解析接口分发时的 IMT 冲突。
- `art_quick_deoptimize`——处理从已编译代码回到解释器的去优化。

每种架构（ARM、ARM64、x86、x86-64、RISC-V）在 `art/runtime/arch/<isa>/quick_entrypoints_<isa>.S` 中都有自己对这些汇编桩码的实现。

### 18.4.15 内联缓存（Inline Caches）

内联缓存是一种剖析机制，记录在虚调用点观察到的具体类型。当 Nterp 或基线 JIT 代码执行虚调用时，内联缓存会使用接收者的类进行更新。

内联缓存的类型：

- **单态（Monomorphic）**——观察到单一类型（最常见，允许内联）
- **多态（Polymorphic）**——观察到 2-4 种类型（可以生成类型检查级联）
- **超多态（Megamorphic）**——类型太多（回退到 vtable 分发）

优化编译器使用内联缓存数据来：

1. 投机性地内联单态目标并加上类型守卫
2. 为多态调用点生成类型检查级联
3. 将超多态调用点保留为虚分发

### 18.4.16 ProfilingInfo

`ProfilingInfo`（`art/runtime/jit/profiling_info.h`）结构体存储由解释器和基线 JIT 代码收集的每方法剖析数据：

- **内联缓存（Inline caches）**——每个调用点的接收者类型
- **分支数据（Branch data）**——哪些分支被采纳/未采纳
- **方法计数器（Method counters）**——调用次数

ProfilingInfo 分配在 JIT 代码缓存的数据区域中，并与过时的已编译代码一起进行垃圾收集。

### 18.4.17 JIT 内存区域

`JitMemoryRegion`（`art/runtime/jit/jit_memory_region.h`）管理用于 JIT 编译代码的可执行内存。它使用双重映射技术：

1. **可写映射**——供 JIT 编译器写入生成的代码。此映射具有写权限但不可执行。
2. **可执行映射**——供运行时执行已编译代码。此映射具有执行权限但不可写。

两个映射指向相同的物理内存（通过 `memfd` 或 `ashmem`）。这强制执行 W^X（Write XOR Execute，写与执行互斥）安全策略：没有任何内存区域同时可写且可执行。

```mermaid
flowchart LR
    A["JIT Compiler\nThread"] -->|"write"| B["Writable Map\n(RW-, not exec)"]
    B -->|"same physical\nmemory"| C["Executable Map\n(R-X, not write)"]
    C -->|"execute"| D["Application\nThreads"]
```

JIT 代码缓存分为：

- **代码区域**——存储已编译的本机代码（可执行）
- **数据区域**——存储元数据、剖析信息、根（不可执行）

```
// art/runtime/jit/jit_code_cache.h, line 84
using CodeCacheBitmap = gc::accounting::MemoryRangeBitmap<kJitCodeAccountingBytes>;
```

### 18.4.18 JIT 代码垃圾收集

JIT 代码缓存容量有限。当它填满时，JIT 执行代码垃圾收集（Code GC）以回收来自以下对象的空间：

- 已被新编译取代的方法
- 属于已卸载类加载器的方法
- 不再热门的方法（基于调用计数）

代码 GC 使用 `CodeCacheBitmap` 来追踪哪些代码条目是存活的。在代码 GC 清除期间：

1. 遍历所有线程的栈，找出当前在栈上的方法。
2. 遍历所有 `ArtMethod` 入口点，找出当前已安装的代码。
3. 将所有被引用的代码条目标记为存活。
4. 释放未标记的代码条目。

代码 GC 可以通过设置 `GarbageCollectCode(false)` 来禁用，这种情况发生在：

- 启用了调试信息生成（需要稳定的代码地址）
- `JitAtFirstUse()` 模式激活时（防止死锁）

### 18.4.19 Profile 文件格式

Profile 文件（`.prof`）使用 `art/libprofile/profile/profile_compilation_info.h` 中定义的二进制格式。格式包含：

1. **文件头（File header）**——魔数、版本、校验和
2. **DEX 文件记录（DEX file records）**——对于每个 DEX 文件：
   - DEX 文件位置和校验和
   - 热门方法集（位图或方法索引列表）
   - 启动方法集
   - 启动后方法集
3. **内联缓存数据（Inline cache data）**——对于每个被剖析的调用点：
   - 方法索引
   - 调用指令的 DEX PC
   - 观察到的接收者类型

`profman` 工具（`art/profman/`）提供 Profile 文件操作：

- `profman --dump-only`——以人类可读格式导出 Profile
- `profman --create-profile-from`——从文本格式创建 Profile
- `profman --profile-file`——合并多个 Profile
- `profman --generate-boot-image-profile`——生成启动镜像 Profile

### 18.4.20 编译原因

Android 系统追踪每次编译的执行原因。常见的编译原因包括：

| 原因 | 触发条件 | 典型过滤器 |
|--------|---------|----------------|
| `first-boot` | 恢复出厂设置后首次开机 | speed-profile |
| `boot-after-ota` | 系统更新后开机 | speed-profile |
| `install` | 应用安装 | verify/speed-profile |
| `bg-dexopt` | 后台优化 | speed-profile |
| `inactive` | 应用长时间未使用 | verify（空间回收） |
| `cmdline` | 手动 `cmd package compile` | 按指定 |
| `ab-ota` | A/B OTA 优化 | speed-profile |
| `prebuilt` | 预构建在系统镜像上 | speed/speed-profile |

编译原因存储在 OAT 头的 `kCompilationReasonKey` 字段中，并可通过 `oatdump` 查看。

### 18.4.21 Profile 保存器

`ProfileSaver`（`art/runtime/jit/profile_saver.h`）在一个后台线程中运行，并定期将剖析数据写入磁盘：

```
// art/runtime/jit/jit.h, lines 288-292
void StartProfileSaver(const std::string& profile_filename,
                       const std::vector<std::string>& code_paths,
                       const std::string& ref_profile_filename,
                       AppInfo::CodeType code_type);
```

Profile 数据包括：

- 热门方法（带有调用计数的方法索引）
- 启动方法（应用启动期间调用的方法）
- 内联缓存数据（在调用点观察到的接收者类型）
- 热门类（启动期间使用的类）
## 18.5 垃圾回收（Garbage Collection）

ART 的垃圾回收器（garbage collector）回收那些不再可达（reachable）的对象所占用的内存。GC 子系统是影响应用性能最关键的部分之一——GC 暂停（pause）会直接影响 UI 流畅度。

源码：`art/runtime/gc/`（包括 `heap.h`、`heap.cc`、`collector/`、`space/`、`accounting/`）。

### 18.5.1 GC 架构概览（GC Architecture Overview）

```mermaid
flowchart TD
    A["gc::Heap\n(art/runtime/gc/heap.h)"] --> B["Spaces"]
    A --> C["Collectors"]
    A --> D["Accounting"]
    A --> E["Reference\nProcessor"]

    B --> B1["RegionSpace\n(main allocation)"]
    B --> B2["LargeObjectSpace\n(>12KB objects)"]
    B --> B3["NonMovingSpace\n(class objects, etc.)"]
    B --> B4["ImageSpace\n(boot image)"]
    B --> B5["ZygoteSpace\n(pre-fork objects)"]

    C --> C1["ConcurrentCopying\n(CC)"]
    C --> C2["MarkCompact\n(CMC)"]
    C --> C3["MarkSweep\n(MS/CMS)"]
    C --> C4["SemiSpace\n(SS)"]

    D --> D1["CardTable"]
    D --> D2["SpaceBitmap"]
    D --> D3["ReadBarrierTable"]
    D --> D4["ModUnionTable"]
```

### 18.5.2 回收器类型（Collector Types）

ART 支持多种回收器类型，定义在 `art/runtime/gc/collector_type.h`（第 28-68 行）：

```
enum CollectorType {
  kCollectorTypeNone,
  kCollectorTypeMS,           // Non-concurrent mark-sweep
  kCollectorTypeCMS,          // Concurrent mark-sweep
  kCollectorTypeCMC,          // Concurrent mark-compact
  kCollectorTypeCMCBackground,
  kCollectorTypeSS,           // Semi-space
  kCollectorTypeHeapTrim,
  kCollectorTypeCC,           // Concurrent copying (default)
  kCollectorTypeCCBackground,
  ...
};
```

默认回收器在构建时确定：

```
// art/runtime/gc/collector_type.h, lines 71-83
static constexpr CollectorType kCollectorTypeDefault =
#if ART_DEFAULT_GC_TYPE_IS_CMC
    kCollectorTypeCMC
#elif ART_DEFAULT_GC_TYPE_IS_SS
    kCollectorTypeSS
#elif ART_DEFAULT_GC_TYPE_IS_CMS
    kCollectorTypeCMS
#elif ART_DEFAULT_GC_TYPE_IS_MS
    kCollectorTypeMS
#else
#error "ART default GC type must be set"
#endif
    ;
```

在现代 Android 设备上，**并发复制（Concurrent Copying，CC）** 回收器是标准配置。较新的设备可能会采用支持 userfaultfd 的**并发标记-整理（Concurrent Mark-Compact，CMC）** 回收器。

### 18.5.3 分配器类型（Allocator Types）

ART 针对不同堆空间支持多种分配器类型：

```
// art/runtime/gc/allocator_type.h
enum AllocatorType {
  kAllocatorTypeBumpPointer,     // Bump pointer for region space
  kAllocatorTypeTLAB,            // Thread-local allocation buffer
  kAllocatorTypeRosAlloc,        // Runs-of-Slots allocator
  kAllocatorTypeDlMalloc,        // Doug Lea's malloc
  kAllocatorTypeNonMoving,       // Non-moving space allocator
  kAllocatorTypeLOS,             // Large Object Space
  kAllocatorTypeRegion,          // Region-based allocator
  kAllocatorTypeRegionTLAB,      // Region-based TLAB
};
```

CC 回收器的默认分配器是 `kAllocatorTypeRegionTLAB`：每个线程都会在区域空间（region space）中获得一个 TLAB（线程本地分配缓存区），以实现快速、无锁分配。

对于不可移动空间（non-moving space），优先使用 `kAllocatorTypeRosAlloc`（`art/runtime/gc/allocator/rosalloc.h`）。RosAlloc（Runs of Slots Allocator）是一种线程感知、基于大小类的分配器，提供以下特性：

- 针对常用大小类的每线程空闲列表（free list）
- 小对象的无锁分配
- GC 期间高效的批量释放
- 按 run 进行内存记账

### 18.5.4 记账基础设施（Accounting Infrastructure）

GC 记账子系统（`art/runtime/gc/accounting/`）提供了跟踪活跃对象和脏区域所需的数据结构：

#### 卡片表（Card Table，`card_table.h`）

卡片表将堆划分为固定大小的卡片（每张 128 字节）。每张卡片有一个字节表示其状态：

- **Clean（干净）**—— 此区域内的引用未被修改
- **Dirty（脏）**—— 至少发生了一次引用写入

在进行分代（generational）或并发（concurrent）回收时，只需扫描脏卡片来查找跨代或跨空间引用。扫描后，卡片会被清理干净。

#### 空间位图（Space Bitmap，`space_bitmap.h`）

一种位图，堆上每个对象对齐大小（object-alignment-sized）的块对应一个位。用于：

- **活跃位图（Live bitmap）**—— 标记哪些位置包含活跃对象
- **标记位图（Mark bitmap）**—— 在标记阶段用于跟踪可达对象

GC 完成后，标记位图会成为新的活跃位图（位图交换）。

#### 修改联合表（Mod Union Table，`mod_union_table.h`）

跟踪从免疫空间（immune spaces，如启动映像、zygote 空间）指向回收空间的引用。由于免疫空间不会被回收，因此必须通过修改联合表而不是扫描整个免疫空间来发现它们发出的引用。

#### 读屏障表（Read Barrier Table，`read_barrier_table.h`）

供 CC 回收器使用，用于跟踪哪些堆区域需要进行读屏障处理。当变更者（mutator）从读屏障表中的区域读取引用时，必须检查所引用的对象是否需要复制到 to-space。

### 18.5.5 并发复制回收器（Concurrent Copying Collector）

CC 回收器（`art/runtime/gc/collector/concurrent_copying.h`）是 ART 的主要垃圾回收器。它采用基于区域的复制算法，可以大部分工作与应用（变更者）线程并发执行。

```
// art/runtime/gc/collector/concurrent_copying.h, lines 59-76
class ConcurrentCopying : public GarbageCollector {
 public:
  static constexpr bool kEnableNoFromSpaceRefsVerification = kIsDebugBuild;
  static constexpr bool kEnableFromSpaceAccountingCheck = kIsDebugBuild;
  static constexpr bool kVerboseMode = false;
  static constexpr bool kGrayDirtyImmuneObjects = true;

  ConcurrentCopying(Heap* heap,
                    bool young_gen,
                    bool use_generational_cc,
                    const std::string& name_prefix = "",
                    bool measure_read_barrier_slow_path = false);
  ...
};
```

#### CC 回收阶段

CC 回收器运行五个阶段：

```mermaid
sequenceDiagram
    participant M as Mutator Threads
    participant GC as GC Thread

    Note over GC: InitializePhase
    GC->>GC: Bind bitmaps, prepare mark stack

    Note over M,GC: MarkingPhase (concurrent)
    GC->>M: Flip thread roots (brief pause)
    M->>M: Read barriers copy from-space to to-space
    GC->>GC: Scan mark stack, gray immune objects
    GC->>GC: Process references

    Note over M,GC: CopyingPhase (concurrent)
    GC->>GC: Scan dirty/aged cards
    GC->>GC: Copy remaining from-space objects

    Note over GC: ReclaimPhase
    GC->>GC: Sweep non-moving space
    GC->>GC: Swap bitmaps

    Note over GC: FinishPhase
    GC->>GC: Release from-space regions
    GC->>GC: Update statistics
```

1. **初始化阶段（InitializePhase）**—— 绑定位图，准备标记栈，捕获活跃栈冻结大小。
2. **标记阶段（MarkingPhase）**—— 在短暂的 STW（Stop-The-World，停止世界）暂停中翻转线程根（thread roots）。翻转后，变更者线程使用读屏障帮助 GC 将对象从 from-space 复制到 to-space。GC 线程并发扫描标记栈。
3. **复制阶段（CopyingPhase）**—— 扫描脏卡片和老化卡片表条目，查找从免疫空间（启动映像、zygote 空间）指向区域空间的引用。复制任何剩余的 from-space 对象。
4. **回收阶段（ReclaimPhase）**—— 清扫不可移动空间和大对象空间。交换分配位图。
5. **完成阶段（FinishPhase）**—— 释放已撤离区域，重置标记栈，记录性能统计信息。

#### 读屏障（Read Barriers）

CC 回收器使用读屏障来维持“to-space 不变式”：变更者代码看到的每个引用都必须指向一个 to-space 副本。当变更者读取指向 from-space 对象的引用时，读屏障会触发复制到 to-space 并更新该引用。

标记栈模式控制引用的跟踪方式：

```
// art/runtime/gc/collector/concurrent_copying.h, lines 393-401
enum MarkStackMode {
  kMarkStackModeOff = 0,
  kMarkStackModeThreadLocal,  // Thread-local mark stacks
  kMarkStackModeShared,       // Shared GC mark stack with lock
  kMarkStackModeGcExclusive   // GC-only, no lock needed
};
```

#### 转发指针（Forwarding Pointers）

CC 回收器将对象从 from-space 复制到 to-space 时，会在原始对象的锁字中安装一个转发指针（forwarding pointer）。这使得：

- 其他线程遇到该 from-space 对象时可以找到其 to-space 副本
- GC 避免重复复制同一对象
- 读屏障能够高效地重定向引用

```
// art/runtime/gc/collector/concurrent_copying.h, lines 155-156
static mirror::Object* GetFwdPtrUnchecked(mirror::Object* from_ref)
    REQUIRES_SHARED(Locks::mutator_lock_);
```

#### 免疫空间（Immune Spaces）

不受回收影响的空间（启动映像、zygote 空间）称为“免疫空间”。CC 回收器仍然必须扫描免疫空间对象，以查找指向回收空间的引用。通过以下方式高效实现：

1. **修改联合表（Mod union tables）** 用于跟踪免疫空间中的脏页
2. **卡片表扫描（Card table scanning）** 用于查找修改过的引用
3. **灰色标记（Gray marking）** 引用 from-space 对象的免疫对象

```
// art/runtime/gc/collector/concurrent_copying.h, line 386
ImmuneSpaces immune_spaces_;
```

#### 标记栈处理（Mark Stack Processing）

CC 回收器并发处理标记栈：

1. 从标记栈中弹出一个对象。
2. 扫描该对象的所有引用字段。
3. 对于每个指向 from-space 对象的引用，将其复制到 to-space，并将副本压入标记栈。
4. 重复上述步骤，直到标记栈为空。

根据 GC 阶段的不同，标记栈可以处于不同模式：

- **线程本地模式（Thread-local mode）**—— 每个线程有自己的标记栈，以避免竞争。
- **共享模式（Shared mode）**—— 所有线程共享一个带锁的标记栈。
- **GC 独占模式（GC-exclusive mode）**—— 只有 GC 线程访问标记栈。

### 18.5.6 分代回收（Generational Collection）

CC 回收器通过 `use_generational_cc_` 标志支持分代回收：

```
// art/runtime/gc/collector/concurrent_copying.h, lines 340-344
// If true, enable generational collection when using the CC collector,
// i.e. use sticky-bit CC for minor collections and (full) CC for
// major collections.
const bool use_generational_cc_;
const bool young_gen_;
```

在分代模式下：

- **小型（年轻代）回收（Minor / young-gen collections）** 使用粘性位（sticky-bit）标记，仅追踪最近分配的对象和脏卡片。
- **大型（全堆）回收（Major / full collections）** 追踪整个堆，撤离所有 from-space 对象。

GC 类型反映了这一点：

```
// art/runtime/gc/collector/concurrent_copying.h, lines 95-99
GcType GetGcType() const override {
  return (use_generational_cc_ && young_gen_)
      ? kGcTypeSticky
      : kGcTypePartial;
}
```

### 18.5.7 堆空间（Heap Spaces）

`gc::Heap` 类管理多个内存空间：

```
// art/runtime/gc/heap.h, lines 135-151 (selected constants)
class Heap {
 public:
  static constexpr size_t kPartialTlabSize = 16 * KB;
  static constexpr size_t kDefaultInitialSize = 2 * MB;
  static constexpr size_t kDefaultMaximumSize = 256 * MB;
  static constexpr size_t kDefaultNonMovingSpaceCapacity = 64 * MB;
  static constexpr size_t kDefaultMaxFree = 32 * MB;
  static constexpr size_t kDefaultMinFree = kDefaultMaxFree / 4;
  static constexpr size_t kDefaultTLABSize = 32 * KB;
  static constexpr double kDefaultTargetUtilization = 0.6;
  static constexpr double kDefaultHeapGrowthMultiplier = 2.0;
  static constexpr size_t kMinLargeObjectThreshold = 12 * KB;
  ...
};
```

#### 区域空间（RegionSpace）

CC 回收器的主要分配空间。它将内存划分为固定大小的区域（通常每个 256 KB）。

源码：`art/runtime/gc/space/region_space.h`

```
// art/runtime/gc/space/region_space.h, lines 47-55
class RegionSpace final : public ContinuousMemMapAllocSpace {
 public:
  enum EvacMode {
    kEvacModeNewlyAllocated,
    kEvacModeLivePercentNewlyAllocated,
    kEvacModeForceAll,
  };
  ...
};
```

区域大小是 256 KB（`kRegionSize`，`art/runtime/gc/space/region_space.h`，第 236 行），可处于以下几种状态之一：

- **Free（空闲）**—— 可供分配
- **Open（开放）**—— 当前正在分配中（每个线程一个 TLAB）
- **Newly allocated（新分配）**—— 自上次 GC 以来新分配
- **Evacuated（已撤离）**—— 正在从中复制（from-space）
- **To-space（目标空间）**—— 复制对象的目的地
- **Large（大）**—— 大对象跨越多个区域

当 CC 回收器回收一个已撤离区域时，它会通过 `ZeroAndProtectRegion()` 清空并释放底层页，该函数会调用 `art/libartbase/base/mem_map.cc` 中的共享助手 `ZeroMemory()`。在 Android 17 中，该助手再次使用 `MADV_FREE` 而不是 `MADV_DONTNEED`（`ClearMemory()`，第 1300-1315 行）将常驻页面交还给内核。`MADV_FREE` 允许内核在内存压力下惰性回收页面，同时保持页面映射，重新访问零成本，因此一个被释放并快速重新分配的区域可以避免硬缺页错误。此前此路径曾被暂时强制使用 `MADV_DONTNEED`；Android 17 的提交 “Revert 'Temporarily disable MADV_FREE use with CC GC'” 恢复了 `MADV_FREE` 作为常驻内存回收的默认方式，而非驻留页面仍使用 `MADV_DONTNEED`。关于更广泛的 Android 17 内存管理，请参见第 18.11 节。

#### 线程本地分配缓存区（Thread-Local Allocation Buffers，TLABs）

每个线程从区域空间获取一个 TLAB 以实现无锁分配。默认 TLAB 大小为 32 KB，当区域未满时，部分 TLAB 为 16 KB：

```
// art/runtime/gc/heap.h, lines 138-139
static constexpr size_t kPartialTlabSize = 16 * KB;
static constexpr bool kUsePartialTlabs = true;
```

#### 不可移动空间（NonMovingSpace）

不能移动的对象（例如被原生代码引用的类对象）在不可移动空间中分配（默认容量为 64 MB）。

#### 大对象空间（LargeObjectSpace）

大小超过 12 KB 的原始数组被放置在大对象空间中，该空间使用空闲列表（free-list）或基于映射的分配器：

```
// art/runtime/gc/heap.h, lines 167-170
static constexpr space::LargeObjectSpaceType kDefaultLargeObjectSpaceType =
    USE_ART_LOW_4G_ALLOCATOR ?
        space::LargeObjectSpaceType::kFreeList
      : space::LargeObjectSpaceType::kMap;
```

#### 映像空间（ImageSpace）

只读的、内存映射的区域，包含启动映像（`.art` 文件）和应用映像。

### 18.5.8 GC 触发条件（GC Triggers）

GC 可能由多种原因触发，枚举在 `art/runtime/gc/gc_cause.h`（第 28-69 行）中：

```
enum GcCause {
  kGcCauseNone,                    // Invalid placeholder
  kGcCauseForAlloc,                // Allocation failure
  kGcCauseBackground,              // Proactive background GC
  kGcCauseExplicit,                // System.gc()
  kGcCauseForNativeAlloc,          // Native allocation watermark exceeded
  kGcCauseCollectorTransition,     // Foreground/background transition
  kGcCauseDisableMovingGc,         // GetPrimitiveArrayCritical
  kGcCauseTrim,                    // Heap trim
  kGcCauseInstrumentation,         // Instrumentation exclusion
  kGcCauseAddRemoveAppImageSpace,  // Image space changes
  kGcCauseDebugger,                // Debugger exclusion
  kGcCauseHomogeneousSpaceCompact, // Background compaction
  kGcCauseClassLinker,             // Class linker operations
  kGcCauseJitCodeCache,            // JIT code cache operations
  kGcCauseAddRemoveSystemWeakHolder,
  kGcCauseHprof,                   // Heap profiling
  kGcCauseGetObjectsAllocated,
  kGcCauseProfileSaver,            // Profile saver
  kGcCauseDeletingDexCacheArrays,  // Startup optimization
};
```

### 18.5.9 引用处理（Reference Processing）

`ReferenceProcessor`（`art/runtime/gc/reference_processor.h`）处理 Java 引用对象（`SoftReference`、`WeakReference`、`PhantomReference`、`FinalizerReference`）：

```
// art/runtime/gc/reference_processor.h, lines 47-64
class ReferenceProcessor {
 public:
  ReferenceProcessor();
  void Setup(Thread* self, collector::GarbageCollector* collector,
             bool concurrent, bool clear_soft_references);
  void ProcessReferences(Thread* self, TimingLogger* timings);
  void EnableSlowPath();
  ObjPtr<mirror::Object> GetReferent(Thread* self,
                                      ObjPtr<mirror::Reference> reference);
  ...
};
```

GC 期间：

1. 如果内存不足（由 `clear_soft_references` 标志控制），则清除**软引用（Soft references）**。
2. 清除指向不可达对象的**弱引用（Weak references）**。
3. 将**终结器引用（Finalizer references）** 入队以待终结。
4. 在引用的对象被回收后，将**虚引用（Phantom references）** 入队。

### 18.5.10 卡片表（Card Table）

卡片表（`art/runtime/gc/accounting/card_table.h`）跟踪自上次 GC 以来哪些内存区域被写入过。每张卡片代表堆的一个固定大小的区域。当引用字段被写入时，相应的卡片被“弄脏”（dirtied）。在 GC 期间，仅需扫描脏卡片来查找跨代或跨空间引用。

### 18.5.11 GC 性能目标（GC Performance Targets）

ART 的 GC 旨在最小化暂停时间：

```
// art/runtime/gc/heap.h, lines 146-149
static constexpr size_t kDefaultLongPauseLogThreshold = MsToNs(5);
static constexpr size_t kDefaultLongPauseLogThresholdGcStress = MsToNs(50);
static constexpr size_t kDefaultLongGCLogThreshold = MsToNs(100);
static constexpr size_t kDefaultLongGCLogThresholdGcStress = MsToNs(1000);
```

超过 5 ms 的暂停会被记录为“长暂停（long pause）”。总计超过 100 ms 的 GC 周期会被记录为“长 GC（long GC）”。这些阈值有助于开发者识别与 GC 相关的卡顿。

### 18.5.12 原生内存跟踪（Native Memory Tracking）

ART 监控原生内存分配，并在原生分配超出高水位线时触发 GC。通知间隔取决于平台：

```
// art/runtime/gc/heap.h, lines 179-183
#ifdef __ANDROID__
static constexpr uint32_t kNotifyNativeInterval = 64;
#else
static constexpr uint32_t kNotifyNativeInterval = 384;
#endif
```

### 18.5.13 对象分配（Object Allocation）

对象分配遵循通过 TLAB 的快速路径（fast path）和通过堆分配器的慢速路径（slow path）。主要分配入口点是 `Heap::AllocObject()`：

```
// art/runtime/gc/heap.h, lines 256-272
template <bool kInstrumented = true, typename PreFenceVisitor>
mirror::Object* AllocObject(Thread* self,
                            ObjPtr<mirror::Class> klass,
                            size_t num_bytes,
                            const PreFenceVisitor& pre_fence_visitor)
    REQUIRES_SHARED(Locks::mutator_lock_) {
  return AllocObjectWithAllocator<kInstrumented>(
      self, klass, num_bytes, GetCurrentAllocator(), pre_fence_visitor);
}
```

对于必须不能移动的对象（如被原生代码引用的类对象），使用单独的分配器：

```
// art/runtime/gc/heap.h, lines 274-292
template <bool kInstrumented = true, typename PreFenceVisitor>
mirror::Object* AllocNonMovableObject(Thread* self,
                                      ObjPtr<mirror::Class> klass,
                                      size_t num_bytes,
                                      const PreFenceVisitor& pre_fence_visitor)
    REQUIRES_SHARED(Locks::mutator_lock_) {
  mirror::Object* obj = AllocObjectWithAllocator<kInstrumented>(
      self, klass, num_bytes, GetCurrentNonMovingAllocator(),
      pre_fence_visitor);
  return obj;
}
```

#### 快速分配路径（TLAB）

CC 回收器的典型分配路径：

1. 检查 TLAB 是否有足够空间。
2. 在 TLAB 内进行指针碰撞分配（bump-allocation）（无需锁，线程本地）。
3. 如果 TLAB 耗尽，从 RegionSpace 请求一个新的 TLAB。
4. 如果 RegionSpace 已满，触发 GC 并重试。

#### 慢速分配路径（Slow Path）

当快速路径失败时：

1. 尝试从新区域分配。
2. 如果没有可用区域，触发并发 GC。
3. 等待 GC 完成。
4. 重试分配。
5. 如果仍然失败，触发更激进的 GC（全堆回收）。
6. 如果仍然失败，抛出 `OutOfMemoryError`。

### 18.5.14 堆构造（Heap Construction）

Heap 构造函数接收大量参数，反映了 GC 配置的复杂性：

```
// art/runtime/gc/heap.h, lines 208-251 (constructor signature)
Heap(size_t initial_size,
     size_t growth_limit,
     size_t min_free,
     size_t max_free,
     double target_utilization,
     bool enable_time_based_gc_trigger,
     size_t memory_gc_cost_factor,
     double foreground_heap_growth_multiplier,
     size_t stop_for_native_allocs,
     size_t capacity,
     size_t non_moving_space_capacity,
     const std::vector<std::string>& boot_class_path,
     ...
     CollectorType foreground_collector_type,
     CollectorType background_collector_type,
     space::LargeObjectSpaceType large_object_space_type,
     size_t large_object_threshold,
     size_t parallel_gc_threads,
     size_t conc_gc_threads,
     bool low_memory_mode,
     bool use_generational_gc,
     ...);
```

关键参数包括：

- `initial_size` / `capacity`—— 堆大小边界
- `target_utilization`—— 活跃对象占堆大小比例的目标值（默认 0.6）
- `foreground_collector_type` / `background_collector_type`—— 前台（交互模式）和后台（空闲模式）下的 GC 算法
- `parallel_gc_threads` / `conc_gc_threads`—— 并行和并发 GC 阶段的线程数
- `use_generational_gc`—— 启用分代回收
- `low_memory_mode`—— 以性能为代价降低内存占用

### 18.5.15 进程状态与 GC 行为（Process State and GC Behavior）

GC 根据应用的进程状态调整其行为：

- **前台（交互模式）**—— 使用前台回收器（通常为 CC）。针对低延迟优化。堆更积极地增长以避免 GC 暂停。
- **后台（空闲模式）**—— 可能切换到后台回收器进行碎整理。减小堆大小以降低内存占用。

`foreground_heap_growth_multiplier`（默认 2.0）控制当应用在前台时，堆可以超出目标利用率多少：

```
// art/runtime/gc/heap.h, line 155
static constexpr double kDefaultHeapGrowthMultiplier = 2.0;
```

### 18.5.16 堆裁剪（Heap Trimming）

当应用转到后台或经过一段不活动期后，可以裁剪堆，将未使用的内存归还给操作系统：

```
// art/runtime/gc/heap.h, line 192
static constexpr uint64_t kHeapTrimWait = MsToNs(5000);
```

裁剪会在最后一次 GC 完成后等待 5 秒再执行，以避免分配与裁剪之间的颠簸。

### 18.5.17 标记-整理回收器（Mark-Compact Collector，CMC）

标记-整理回收器（`art/runtime/gc/collector/mark_compact.h`）是 CC 的一种较新的替代方案，它利用 Linux 的 userfaultfd 机制原地整理堆。这避免了需要单独的 to-space，降低了内存开销。CMC 正在成为新设备的默认选项。

CMC 分两个主要阶段运行：

1. **标记阶段（Mark phase）**—— 使用标记位图并发标记所有可达对象。
2. **整理阶段（Compact phase）**—— 通过将对象向堆的起始方向滑动，在原地整理对象。使用 userfaultfd 处理访问尚未整理页面的变更者线程发生的缺页错误。

相比于 CC 的优势：

- 更低的内存开销（无需单独的 to-space）
- 整理后更好的内存局部性
- 相同堆利用率下更低的常驻内存（RSS）

### 18.5.18 GC 校验（GC Verification）

在调试版本中，ART 可以执行大量的 GC 校验：

```
// art/runtime/gc/heap.h, lines 366-371
void VerifyHeap() REQUIRES(!Locks::heap_bitmap_lock_);
size_t VerifyHeapReferences(bool verify_referents = true)
    REQUIRES(Locks::mutator_lock_);
bool VerifyMissingCardMarks()
    REQUIRES(Locks::heap_bitmap_lock_, Locks::mutator_lock_);
```

校验检查包括：

- 所有引用都指向堆上的有效对象
- 不存在指向已释放对象的悬空引用
- 卡片表条目被正确维护
- 读屏障不变式得到保持
- 没有 from-space 引用逃逸到变更者线程

---
## 18.6 类加载与链接

类链接器（Class Linker）负责加载、验证、解析和初始化 Java 类。它是 ART 中最复杂的组件之一，在 `art/runtime/class_linker.cc` 中由超过 11,700 行代码实现。

源码：`art/runtime/class_linker.h`、`art/runtime/class_linker.cc` (522 KB)。

### 18.6.1 类加载流程

```mermaid
flowchart TD
    A["FindClass(descriptor, class_loader)"] --> B{"In boot\nclass path?"}
    B -->|Yes| C["Search boot_class_path_\nDexFile list"]
    B -->|No| D["Delegate to parent\nClassLoader"]
    D --> E{"Parent found?"}
    E -->|Yes| F["Return parent's class"]
    E -->|No| G["Search this loader's\nDexFiles"]
    C --> H["DefineClass()"]
    G --> H
    H --> I["SetupClass()"]
    I --> J["LoadClass()\n(load fields, methods)"]
    J --> K["LinkClass()"]
    K --> L["VerifyClass()"]
    L --> M["InitializeClass()"]
```

### 18.6.2 ClassLinker 初始化

`ClassLinker` 类（`art/runtime/class_linker.h`，第 167 行）在运行时启动期间创建：

```
// art/runtime/class_linker.h, lines 168-173
class ClassLinker {
 public:
  static constexpr bool kAppImageMayContainStrings = true;
  explicit ClassLinker(InternTable* intern_table,
                       bool fast_class_not_found_exceptions = true);
  virtual ~ClassLinker();
  ...
};
```

提供两种初始化路径：

1. **InitFromBootImage**（第 182 行）—— 从 `.art` 文件加载预编译的启动镜像（Boot Image）。这是生产环境中使用的快速路径。
2. **InitWithoutImage**（第 176 行）—— 从原始 DEX 文件引导。仅在生成启动镜像或测试时使用。

### 18.6.3 FindClass

类加载的主要入口点是 `FindClass()`：

```
// art/runtime/class_linker.h, lines 213-218
ObjPtr<mirror::Class> FindClass(Thread* self,
                                 const char* descriptor,
                                 size_t descriptor_length,
                                 Handle<mirror::ClassLoader> class_loader)
    REQUIRES_SHARED(Locks::mutator_lock_)
    REQUIRES(!Locks::dex_lock_);
```

此方法实现标准的 Java 类加载委托模型：

1. 检查类是否已经加载（在 `ClassTable` 中）。
2. 如果指定了类加载器（Class Loader），则首先委托给父类加载器。
3. 如果父类加载器找不到该类，则搜索此加载器的 DEX 文件。
4. 如果没有指定类加载器（`null`），则搜索引导类路径（Boot Class Path）。

为系统类提供的便利重载：

```
// art/runtime/class_linker.h, lines 230-234
ObjPtr<mirror::Class> FindSystemClass(Thread* self, const char* descriptor)
    REQUIRES_SHARED(Locks::mutator_lock_)
    REQUIRES(!Locks::dex_lock_) {
  return FindClass(self, descriptor, strlen(descriptor),
                   ScopedNullHandle<mirror::ClassLoader>());
}
```

### 18.6.4 DefineClass

一旦找到类的 DEX 文件位置，`DefineClass()` 会创建 `mirror::Class` 对象：

```
// art/runtime/class_linker.h, lines 247-250
ObjPtr<mirror::Class> DefineClass(Thread* self,
                                   const char* descriptor,
                                   size_t descriptor_length,
                                   size_t hash,
                                   ...);
```

这涉及：

1. **在不可移动空间（Non-Moving Space）中分配 Class 对象**。
2. **从 `ClassDef` 设置类元数据**（访问标志、超类索引等）。
3. **加载字段和方法** —— 从类数据中创建 `ArtField` 和 `ArtMethod` 数组。
4. **向类表注册**，以便未来的查找能找到该类。

### 18.6.5 类链接

`LinkClass()` 将已加载的类连接到其类型层次结构中：

1. **超类链接** —— 解析并链接超类。验证它不是 final（不能被继承）并且不是接口（如果使用 `extends` 扩展）。
2. **接口链接** —— 解析所有实现的接口并构建 iftable（接口方法表，Interface Method Table）。
3. **方法链接** —— 填充 vtable（虚方法分发表）和 IMT（接口方法表，Interface Method Table）。
4. **字段布局** —— 计算字段偏移量，处理对齐要求并考虑引用字段排序。
5. **访问检查** —— 验证该类对其超类和接口具有适当的访问权限。

### 18.6.6 类验证

验证确保字节码是类型安全的，并且不违反 JVM 规范。验证器（`art/runtime/verifier/class_verifier.h`）检查每个方法的字节码：

- **类型检查** —— 验证操作数类型与指令要求匹配（例如，`iadd` 操作的是 int 而不是对象）。
- **分支目标** —— 验证所有分支/跳转目标都是有效的指令边界。
- **对象初始化** —— 验证在使用新分配的对象之前调用了 `<init>`。
- **访问控制** —— 验证字段/方法访问遵守 `public`/`protected`/`private` 修饰符。
- **寄存器一致性** —— 验证在控制流合并处寄存器没有冲突的类型使用。

验证结果被缓存在 VDEX 文件的 `VerifierDeps` 部分，因此如果依赖关系没有变化，后续加载可以跳过重新验证。

### 18.6.7 类初始化

`InitializeClass()` 运行类的静态初始化器（`<clinit>`）并初始化静态字段。在类的静态字段可以被访问或调用其静态方法之前，必须先初始化该类。

类的状态经过以下状态（定义在 `art/runtime/class_status.h` 中）：

| 状态 | 含义 |
|--------|---------|
| `kNotReady` | 类尚未加载 |
| `kIdx` | 已加载：索引在 DEX 文件中已解析 |
| `kLoaded` | 字段和方法已加载，但未链接 |
| `kResolving` | 正在解析中 |
| `kResolved` | 超类和接口已解析 |
| `kVerifying` | 正在验证中 |
| `kVerified` | 验证完成 |
| `kInitializing` | `<clinit>` 正在运行 |
| `kInitialized` | 已完全初始化，准备使用 |
| `kVisiblyInitialized` | 初始化对所有线程可见 |

### 18.6.8 接口方法表（IMT）

IMT 是一个基于哈希的分发表，提供快速的接口方法调用。每个类都有一个固定大小的 IMT（通常为 43 个条目）。接口方法索引被哈希映射到 IMT 槽位：

- **单一条目** —— 如果只有一个接口方法映射到一个槽位，该槽位包含一个指向 `ArtMethod` 的直接指针。
- **冲突条目** —— 如果多个接口方法哈希到同一个槽位，该槽位指向一个冲突解析表，该表执行线性搜索。

```mermaid
flowchart TD
    A["invokeinterface\nmethod_idx"] --> B["Hash into IMT\n(method_idx % 43)"]
    B --> C{"IMT slot\ntype?"}
    C -->|"Single method"| D["Direct dispatch"]
    C -->|"Conflict table"| E["Linear search\nin conflict table"]
    E --> F["Found: dispatch"]
    E --> G["Not found:\nAbstractMethodError"]
```

IMT 在常见情况下（无冲突）提供 O(1) 分派，在冲突槽位上退化为 O(n)（实际中很少见）。

### 18.6.9 虚方法表（vtable）

vtable 是一个 `ArtMethod*` 数组，用于提供虚方法分派。每个类继承其父类的 vtable 条目，并覆盖它重新实现的方法。方法的 vtable 索引在链接时分配，并保持不变。

虚分派：`vtable[method.method_index_]` 返回虚方法调用的最派生实现。

### 18.6.10 类链接内部细节

类链接过程是 ART 中最复杂的部分之一。以下是每个链接步骤的更详细视图：

#### 步骤 1：超类解析

```mermaid
flowchart TD
    A["LinkClass(klass)"] --> B["Resolve superclass"]
    B --> C{"Superclass\nfound?"}
    C -->|No| D["Throw\nNoClassDefFoundError"]
    C -->|Yes| E{"Super is\nfinal?"}
    E -->|Yes| F["Throw\nVerifyError"]
    E -->|No| G{"Super is\ninterface?"}
    G -->|Yes| H["Throw\nIncompatibleClassChangeError"]
    G -->|No| I["Set super_class_"]
```

#### 步骤 2：接口解析

对于 `interfaces_off_` 类型列表中的每个接口：

1. 解析接口类型。
2. 验证它确实是一个接口（而不是类）。
3. 通过组合超类的 iftable 与新接口，构建 iftable（接口方法表）。

#### 步骤 3：虚方法链接

虚方法链接填充 vtable：

1. 复制超类的 vtable。
2. 对于此类中声明的每个虚方法：
   a. 检查它是否覆盖了超类的方法（相同名称和签名）。
   b. 如果覆盖，替换 vtable 条目。
   c. 如果是新的，追加到 vtable。
3. 对于尚未实现的每个接口方法：
   a. 检查继承的方法是否提供了实现。
   b. 如果没有实现且该类不是抽象类，则报错。

#### 步骤 4：字段布局

字段布局确定每个字段的内存偏移量：

1. 以超类的实例大小作为基址偏移量。
2. 按类型分组字段，并按最佳打包排序：
   - 引用字段优先（为了 GC 扫描）
   - 然后按递减的对齐要求排序
3. 计算对齐所需的填充。
4. 将类的 `object_size_` 设置为总实例大小。

#### 步骤 5：IMT 填充

构建接口方法表：

1. 对于 iftable 中的每个接口方法：
   a. 将方法哈希到一个 IMT 槽位。
   b. 如果槽位为空，直接存储该方法。
   c. 如果槽位有冲突，创建或扩展冲突表。
2. 将 IMT 安装到类中。

### 18.6.11 类加载器上下文

`ClassLoaderContext`（`art/runtime/class_loader_context.h`）跟踪给定类加载器的 DEX 文件搜索路径。这对于以下方面很重要：

- **dex2oat** —— 需要知道类加载器上下文以正确解析跨 DEX 引用。
- **OAT 文件验证** —— OAT 文件头中存储的类路径必须与当前类加载器上下文匹配，文件才有效。

### 18.6.12 DexCache

每个已加载的 DEX 文件都有一个对应的 `mirror::DexCache` 对象，用于缓存已解析的内容：

- **字符串** —— 从 `StringId` 索引解析
- **类型** —— 已解析的 `mirror::Class` 对象
- **方法** —— 已解析的 `ArtMethod` 指针
- **字段** —— 已解析的 `ArtField` 指针

DexCache 加速重复解析同一实体的过程。未解析的条目包含 `null`，并在首次访问时触发解析尝试。

### 18.6.13 解析：字符串、类型、方法、字段

ClassLinker 为所有主要的 DEX 实体提供解析服务。解析将符号引用（索引）转换为直接的运行时指针，并将结果缓存在 DexCache 中。

#### 字符串解析

```
// art/runtime/class_linker.h, lines 277-288
ObjPtr<mirror::String> ResolveString(dex::StringIndex string_idx,
                                     ArtField* referrer);
ObjPtr<mirror::String> ResolveString(dex::StringIndex string_idx,
                                     ArtMethod* referrer);
ObjPtr<mirror::String> ResolveString(dex::StringIndex string_idx,
                                     Handle<mirror::DexCache> dex_cache);
```

字符串解析从 DEX 文件中读取 MUTF-8 编码的字符串数据，在堆上创建 `mirror::String` 对象，并将其缓存在 DexCache 中。还会查询驻留表（Intern Table）以确保字符串去重。

#### 类型解析

```
// art/runtime/class_linker.h, lines 299-316
ObjPtr<mirror::Class> ResolveType(dex::TypeIndex type_idx,
                                   ObjPtr<mirror::Class> referrer);
ObjPtr<mirror::Class> ResolveType(dex::TypeIndex type_idx,
                                   ArtField* referrer);
ObjPtr<mirror::Class> ResolveType(dex::TypeIndex type_idx,
                                   ArtMethod* referrer);
ObjPtr<mirror::Class> ResolveType(dex::TypeIndex type_idx,
                                   Handle<mirror::DexCache> dex_cache,
                                   Handle<mirror::ClassLoader> class_loader);
```

类型解析通过以下步骤将 `TypeIndex` 转换为 `mirror::Class*`：

1. 从 DEX 文件中查找类型描述符字符串。
2. 使用适当的类加载器调用 `FindClass()`。
3. 将结果缓存在 DexCache 中。

#### 方法解析

```
// art/runtime/class_linker.h, lines 343-385
ArtMethod* LookupResolvedMethod(uint32_t method_idx,
                                ObjPtr<mirror::DexCache> dex_cache,
                                ObjPtr<mirror::ClassLoader> class_loader);
ArtMethod* FindResolvedMethod(ObjPtr<mirror::Class> klass,
                               ObjPtr<mirror::DexCache> dex_cache,
                               ObjPtr<mirror::ClassLoader> class_loader,
                               uint32_t method_idx);
ArtMethod* ResolveMethodId(uint32_t method_idx,
                            Handle<mirror::DexCache> dex_cache,
                            Handle<mirror::ClassLoader> class_loader);
```

方法解析：

1. 解析声明类。
2. 在类层次结构中搜索方法（虚方法查找虚表，静态/私有方法查找直接方法列表）。
3. 检查调用类型兼容性。
4. 验证访问权限。
5. 将解析的 `ArtMethod*` 缓存在 DexCache 中。

#### 字段解析

```
// art/runtime/class_linker.h, lines 395-418
ArtField* ResolveField(uint32_t field_idx, ArtMethod* referrer,
                        bool is_static);
ArtField* ResolveField(uint32_t field_idx,
                        Handle<mirror::DexCache> dex_cache,
                        Handle<mirror::ClassLoader> class_loader,
                        bool is_static);
ArtField* ResolveFieldJLS(uint32_t field_idx,
                           Handle<mirror::DexCache> dex_cache,
                           Handle<mirror::ClassLoader> class_loader);
```

字段解析遵循 Java 语言规范（JLS）规则：

1. 解析声明类。
2. 在该类及其超类中搜索字段。
3. 如果未找到，搜索已实现的接口。
4. 缓存已解析的 `ArtField*`。

`ResolveFieldJLS` 变体遵循 Java 字段解析语义（按照 JLS 定义的顺序搜索类层次结构），而 `ResolveField` 配合 `is_static` 参数直接在静态或实例字段数组中进行查找。

### 18.6.14 ClassTable

`ClassTable`（`art/runtime/class_table.h`）是一个基于哈希的数据结构，将类描述符映射到 `mirror::Class` 对象。每个类加载器（以及引导类路径）都有自己的 ClassTable。

操作：

- **查找** —— 平均 O(1) 时间按描述符查找类
- **插入** —— 注册一个新定义的类
- **遍历** —— 迭代所有类（GC 用于根扫描）
- **大小** —— 报告已加载类的数量

ClassTable 使用读写锁（`classlinker_classes_lock_`）来保护类加载期间的并发访问。

### 18.6.15 类层次结构分析（CHA）

CHA（`art/runtime/cha.h`）跟踪 JIT 编译器在去虚化（Devirtualization）过程中做出的单一实现假设。当加载的类覆盖了之前假设为单一实现的方法时，CHA 会使已编译的代码失效，并触发去优化（Deoptimization）。

这使得推测性去虚化成为可能：当仅知道一个实现时，JIT 可以内联虚拟方法调用，但必须准备好在动态类加载打破假设时进行去优化。

### 18.6.16 AddImageSpaces

对于启动镜像和应用镜像，`AddImageSpaces()` 将预编译的 `.art` 文件映射到堆中，并向类链接器注册它们的类：

```
// art/runtime/class_linker.h, lines 198-203
bool AddImageSpaces(ArrayRef<gc::space::ImageSpace*> spaces,
                    Handle<mirror::ClassLoader> class_loader,
                    ClassLoaderContext* context,
                    std::vector<std::unique_ptr<const DexFile>>* dex_files,
                    std::string* error_msg);
```

这是启动镜像类对所有进程可用的主要机制 —— Zygote 映射它们，子进程通过 `fork()` 继承这些映射。

---
## 18.7 JNI 桥接

Java 原生接口（JNI）是托管 Java 代码调用原生（C/C++）代码以及反向调用的标准机制。ART 的 JNI 实现位于 `art/runtime/jni/`（25 个文件）。

### 18.7.1 JNI 架构

```mermaid
flowchart TD
    A["Java code:\nnative void foo()"] --> B["JNI Trampoline\n(entry point)"]
    B --> C["Managed-to-Native\nTransition"]
    C --> D["Thread State:\nkRunnable -> kNative"]
    D --> E["Native Method\nvia dlsym or registered"]
    E --> F["JNIEnv Functions\n(FindClass, GetMethodID, etc.)"]
    F --> G["Native-to-Managed\nCallbacks"]
    G --> H["Native-to-Managed\nTransition"]
    H --> I["Thread State:\nkNative -> kRunnable"]
```

### 18.7.2 JavaVMExt

`JavaVMExt`（`art/runtime/jni/java_vm_ext.h`，第 50 行）通过 ART 特有功能扩展了标准的 JNI `JavaVM` 接口：

```
// art/runtime/jni/java_vm_ext.h, lines 50-57
class JavaVMExt : public JavaVM {
 public:
  static std::unique_ptr<JavaVMExt> Create(Runtime* runtime,
                                           const RuntimeArgumentMap& runtime_options,
                                           std::string* error_msg);
  ~JavaVMExt();
  ...
};
```

主要职责：

- **原生库加载** -- `LoadNativeLibrary()`（第 106 行）加载共享库并调用 `JNI_OnLoad`。
- **全局引用** -- 管理全局和弱全局引用表。
- **CheckJNI** -- 可选的 JNI 参数校验，用于调试。

```
// art/runtime/jni/java_vm_ext.h, lines 106-110
bool LoadNativeLibrary(JNIEnv* env,
                       const std::string& path,
                       jobject class_loader,
                       jclass caller_class,
                       std::string* error_msg);
```

### 18.7.3 JNIEnvExt

`JNIEnvExt`（`art/runtime/jni/jni_env_ext.h`，第 40 行）通过线程局部状态扩展了标准的 JNI `JNIEnv`：

```
// art/runtime/jni/jni_env_ext.h, lines 40-44
class JNIEnvExt : public JNIEnv {
 public:
  static JNIEnvExt* Create(Thread* self, JavaVMExt* vm, std::string* error_msg);
  static jint GetEnvHandler(JavaVMExt* vm, void** out, jint version);
  ~JNIEnvExt();
  ...
};
```

关键特性：

- **局部引用表** -- `locals_` 管理每个帧的局部引用。
- **引用帧** -- `PushFrame()` / `PopFrame()` 管理 JNI 局部引用帧，实现有界引用生命周期。
- **监视器追踪** -- `RecordMonitorEnter()` / `CheckMonitorRelease()` 在 CheckJNI 模式下追踪监视器操作。
- **临界区** -- `critical_` 计数器追踪活跃的 `GetPrimitiveArrayCritical` / `GetStringCritical` 调用，这些调用会阻止 GC 移动对象。

### 18.7.4 原生方法注册

原生方法可以通过两种方式注册：

1. **动态链接** -- ART 使用 `dlsym()` 通过 JNI 名称修饰后的名称（例如 `Java_com_example_MyClass_nativeMethod`）查找原生方法。

2. **显式注册** -- `RegisterNatives()` 直接注册原生方法的函数指针，绕过 `dlsym()`。

`JNI dlsym lookup trampoline`（桩类型 `kJNIDlsymLookupTrampoline`，位于 `art/runtime/oat/oat.h` 第 37 行）是动态链接原生方法的入口点。在首次调用时，它通过 `dlsym()` 解析原生函数并修补该方法的入口点。

### 18.7.5 托管到原生的转换

当托管代码调用原生方法时，ART 必须：

1. **转换线程状态** 从 `kRunnable` 到 `kNative`。在原生状态下，线程不会被 GC 检查点挂起。
2. **压入托管帧** 到栈上，并附上用于栈遍历的方法信息。
3. **处理调用约定** -- 将托管调用约定参数转换为原生（C/C++）调用约定。
4. **设置 JNIEnv** -- 将 `JNIEnv*` 作为第一个参数传递给原生函数。
5. **处理返回值** -- 将原生返回值转换回托管类型。

### 18.7.6 原生到托管的转换

当原生代码回调托管代码（例如通过 `CallVoidMethod()`）时，ART 必须：

1. **转换线程状态** 从 `kNative` 回到 `kRunnable`。
2. **检查待处理的异常**。
3. **检查 GC 挂起请求** 并根据需要遵从。
4. **解析目标方法**（如需要）。
5. **调用方法** 通过合适的入口点。

### 18.7.7 CheckJNI

CheckJNI（`art/runtime/jni/check_jni.cc`）是一个调试工具，它包裹所有 JNI 函数并添加额外验证：

- 验证 `jobject` 引用是否有效（未过期，需要时不为空）。
- 验证 `jmethodID` 和 `jfieldID` 是否与期望类型匹配。
- 验证数组访问是否在边界内。
- 验证是否遵循临界区规则。
- 检测线程安全违规（例如使用来自其他线程的错误 `JNIEnv`）。

对于可调试应用，CheckJNI 默认启用，也可以通过 `-Xcheck:jni` 全局启用。

### 18.7.8 JNI 临界区

`GetPrimitiveArrayCritical()` 和 `GetStringCritical()` 提供指向数组/字符串数据的直接指针，无需复制。当临界区处于活动状态时，GC 无法移动对象，这可能会降低 GC 性能：

```
// art/runtime/jni/jni_env_ext.h, lines 95-100
uint32_t GetCritical() const { return critical_; }
void SetCritical(uint32_t new_critical) { critical_ = new_critical; }
uint64_t GetCriticalStartUs() const { return critical_start_us_; }
```

### 18.7.9 间接引用表

JNI 对象引用（`jobject`、`jclass`、`jstring` 等）并非指向托管对象的直接指针。相反，它们是间接引用表（`art/runtime/jni/indirect_reference_table.h`）中的索引。这种间接性使得 GC 可以在不移除 JNI 引用的情况下移动对象。

存在三种类型的引用表：

- **局部引用表** -- 每个 JNIEnv 所有，生命周期有界
- **全局引用表** -- 进程范围，需要显式删除
- **弱全局引用表** -- 进程范围，由 GC 清除

### 18.7.10 JNI 跳板类型

OAT 文件包含多种与 JNI 相关的跳板：

```mermaid
flowchart TD
    A["Native Method Call"] --> B{"Entry Point\nType?"}
    B -->|"kJNIDlsymLookupTrampoline"| C["dlsym lookup\n(first call)"]
    B -->|"kJNIDlsymLookupCriticalTrampoline"| D["Critical native\ndlsym lookup"]
    B -->|"kQuickGenericJNITrampoline"| E["Generic JNI\nbridge (slow path)"]
    B -->|"Direct function\npointer"| F["Registered native\n(fast path)"]
    C -->|"Found"| G["Patch entry point\nto function"]
    D -->|"Found"| G
    E --> H["Handle arguments\nand transitions"]
```

1. **JNI dlsym 查找跳板** -- 用于其原生实现尚未通过 `dlsym()` 解析的方法。首次调用时，它按名称解析函数并修补入口点。

2. **JNI dlsym 查找临界跳板** -- 与上述类似，但用于使用精简调用约定的 `@CriticalNative` 方法，这些方法不带 `JNIEnv*` 和 `jobject` 参数。

3. **Quick 通用 JNI 跳板** -- 一个通用桥接，处理任何 JNI 方法的托管到原生转换。它整理参数、转换线程状态并处理返回值。

4. **直接函数指针** -- 在 `RegisterNatives()` 之后或 dlsym 跳板解析函数后，入口点被修补为直接调用原生函数。

### 18.7.11 @CriticalNative 和 @FastNative

ART 支持两种 Android 特有的 JNI 优化：

**@FastNative** -- 使用 `@FastNative` 注解的方法使用优化的调用约定，该约定：

- 跳过 `JNIEnv*` 栈分配开销
- 保持线程处于 `kRunnable` 状态（而非 `kNative`）
- 不自动处理异常
- 对于不需要完整 JNI 服务的方法来说更快

**@CriticalNative** -- 使用 `@CriticalNative` 注解的方法使用更精简的约定：

- 不传递 `JNIEnv*` 或 `jobject`（jclass）参数
- 完全没有线程状态转换
- 不能调用任何 JNI 函数
- 不能访问 Java 对象
- 可能的最快原生调用路径
- 适用于纯计算（例如数学运算）

### 18.7.12 栈遍历

当 GC 需要找到所有根引用，或者当异常正在展开时，ART 必须遍历混合的托管/原生调用栈。栈遍历器必须处理：

- **编译帧** -- 使用栈映射来查找根引用和去优化点。
- **解释器帧** -- 遍历影子帧链。
- **JNI 帧** -- 识别托管调用者和原生被调用者。
- **转换帧** -- 托管/原生边界处的特殊帧。

栈遍历器在 `art/runtime/stack.h` 中实现，是 ART 架构中最敏感的部分之一，因为它必须理解每种指令集架构的调用约定和帧布局。
## 18.8 odrefresh 与 OTA

`odrefresh`（设备端刷新，On-Device Refresh）负责确保 AOT 编译产物在系统更新（OTA）、APEX 模块更新或系统属性变更后保持最新。

源代码：`art/odrefresh/`（33 个文件）。

### 18.8.1 目的

设备在更新后启动时，预编译的启动映像（boot image）和系统服务器产物（system server artifacts）可能已过时，原因如下：

1. ART APEX 已更新，包含了新的编译器或运行时。
2. 启动类路径（boot classpath）中的 JAR 已发生更改。
3. 系统服务器 JAR 已更新。
4. 影响编译的系统属性已更改。

`odrefresh` 会检测到这些情况，并使用 `dex2oat` 触发重新编译。

### 18.8.2 架构

```mermaid
graph TD
    A[系统启动] --> B{是否满足编译前置条件？}
    B -->|是| C[检查缓存信息]
    C --> D{需要重新编译？}
    D -->|是| E[编译启动映像]
    E --> F[编译系统服务器]
    F --> G[更新缓存信息]
    G --> H[通知 odsign]
    D -->|否| I[结束]
    B -->|否| I
    H --> I
```

### 18.8.3 OnDeviceRefresh 类

主类是 `OnDeviceRefresh`（`art/odrefresh/odrefresh.h`，第159行）：

```cpp
class OnDeviceRefresh final {
 public:
  int Run(std::unique_ptr<OdRefreshMetrics> metrics);
  bool ShouldCompile(int64_t* error_code) const;
  // ...
};
```

### 18.8.4 前置条件检查

在编译之前，`odrefresh` 使用分层方法检查前置条件：

```cpp
bool CheckPrecondition(const std::vector<std::string>& boot_classpath,
                       const std::vector<std::string>& system_server_classpath,
                       /* ... */);
```

该检查会验证：

1. **APEX 版本** — 是否有 APEX 已更新？
2. **启动类路径校验和** — BCP JAR 的校验和是否匹配？
3. **系统属性** — 与编译相关的属性是否已更改？
4. **产物存在性** — 所有预期的输出文件是否都存在？

### 18.8.5 编译选项

`CompilationOptions` 结构体定义了需要编译的内容：

```cpp
struct CompilationOptions {
  bool compile_boot_image = false;
  bool compile_system_server = false;
  // ...
};
```

启动映像的结构如下：

```cpp
struct BootImageComponents {
  std::string primary;
  std::string framework_extension;
  std::string mainline_extension;
};
```

这两个启动映像分别是：

1. **主启动映像（Primary boot image）** — 核心 ART 和框架类
2. **Mainline 扩展 (Mainline extension)** — 来自 Mainline 可更新模块的类

### 18.8.6 缓存信息

`odrefresh` 维护一个缓存信息文件（XML），记录上次编译时的状态。在后续启动时，它会将当前状态与缓存信息进行比较，以确定是否需要重新编译。

缓存信息包括：

- APEX 版本及最后更新时间戳
- 启动类路径各组件的校验和
- 系统服务器各组件的校验和
- 系统属性值
- dex2oat 启动类路径配置

### 18.8.7 编译结果

`CompilationResult` 结构体用于追踪每次编译的结果：

```cpp
struct CompilationResult {
  enum Status { kSuccess, kFailure, kUnknown };
  Status status;
  int32_t exit_code;
  // ...
};
```

### 18.8.8 指标与报告

`odrefresh` 会收集详细的指标（`art/odrefresh/odr_metrics.h`），涵盖编译时间、触发原因、成功/失败状态以及 dex2oat 退出代码。这些指标通过 statsd（`art/odrefresh/odr_statslog_android.cc`）上报至系统，用于监控整个设备集群的编译健康状况。

### 18.8.9 odrefresh 执行流程（详细）

启动时 `odrefresh` 的完整执行流程：

```mermaid
sequenceDiagram
    participant Boot as 启动流程
    participant odr as odrefresh
    participant FS as 文件系统
    participant d2o as dex2oat
    participant ods as odsign

    Boot->>odr: 触发
    odr->>odr: 检查前置条件
    odr->>FS: 读取缓存信息
    odr->>odr: 确定需要编译
    odr->>d2o: 编译启动映像（可能多次调用）
    d2o-->>odr: 结果
    odr->>d2o: 编译系统服务器
    d2o-->>odr: 结果
    odr->>FS: 暂存编译产物
    odr->>FS: 原子性重命名至最终位置
    odr->>FS: 更新缓存信息
    odr->>ods: 请求对产物进行 fs-verity 签名
    ods-->>odr: 完成
    odr->>Boot: 报告状态
```

### 18.8.10 时间管理

`odrefresh` 仔细管理编译时间，以避免延迟启动：

- 设置最大执行时间限制，防止编译失控阻碍设备启动。
- 每个 `dex2oat` 调用均有单进程超时限制。
- 编译进度会被跟踪，以便在超时时能够保存部分结果。

### 18.8.11 暂存与原子性

为防止因编译中断而导致损坏，`odrefresh` 采用暂存目录模式：

1. 创建一个临时暂存目录。
2. 将所有编译输出写入暂存目录。
3. 成功时，原子性地将暂存目录中的内容重命名到最终位置。
4. 失败时，删除暂存目录。

这确保了产物目录中始终只包含完整有效的旧产物或新产物，而不会出现部分写入的中间状态。

### 18.8.12 fs-verity 集成

编译后的产物通过 odsign（设备端签名）并借助 fs-verity（基于文件的验证）进行保护。`odrefresh` 生成新产物后，odsign 会将其添加到 fs-verity 以检测是否存在篡改。`RefreshExistingArtifacts()` 方法用于处理旧版 odsign 在重新添加已有文件时存在的问题：

```cpp
bool RefreshExistingArtifacts(/* ... */) {
  // Workaround for older odsign that fails on re-adding.
  // ...
}
```

### 18.8.13 启动映像布局

启动映像被拆分为多个文件以实现模块化：

| 组件 | 内容 | 位置 |
|-----------|---------|----------|
| 主启动映像 | 核心 ART 类 | `/system/framework/` |
| 框架扩展 | 框架类 | `/system/framework/` |
| Mainline 扩展 | Mainline 模块类 | `/data/misc/apexdata/com.android.art/` |
| 系统服务器 | 系统服务器 JAR | `/data/misc/apexdata/com.android.art/` |

暂存目录模式确保了原子性更新：产物首先被写入暂存目录，然后再被重命名至目标位置。
## 18.9 libnativeloader

`libnativeloader` 负责管理每个应用原生（C/C++）共享库的加载方式，强制实施命名空间隔离（namespace isolation），以防止应用访问内部平台库。

源代码：`art/libnativeloader/`（23 个文件）。

### 18.9.1 目的

Android 基于命名空间（namespace）的库加载服务于以下几个目标：

1. **API 强制（API enforcement）** -- 应用只能链接到公共 NDK（Native Development Kit）库。内部平台库被隐藏。
2. **供应商隔离（Vendor isolation）** -- 供应商库（位于 `/vendor`）与系统库隔离，以支持 Project Treble。
3. **APEX 隔离（APEX isolation）** -- APEX（Android Pony Express）模块中的库拥有专用命名空间。
4. **安全（Security）** -- 防止应用加载任意系统库来利用内部 API。

### 18.9.2 架构

```mermaid
flowchart TD
    A["System.loadLibrary('foo')"] --> B["Runtime.loadLibrary0()"]
    B --> C["NativeLoader\n(art/libnativeloader)"]
    C --> D{"ClassLoader\ntype?"}
    D -->|"Boot CL"| E["Default namespace"]
    D -->|"App CL"| F["LibraryNamespaces::Create()"]
    F --> G["Create linker\nnamespace"]
    G --> H["Configure\nlinks & paths"]
    H --> I["android_dlopen_ext()\nwith namespace"]
    E --> J["dlopen()"]
```

### 18.9.3 库命名空间

`LibraryNamespaces` 类（`art/libnativeloader/library_namespaces.h`，第 67 行）是核心管理器：

```
// art/libnativeloader/library_namespaces.h, lines 67-99
class LibraryNamespaces {
 public:
  LibraryNamespaces() : initialized_(false), app_main_namespace_(nullptr) {}

  void Initialize();
  void Reset();
  Result<NativeLoaderNamespace*> Create(JNIEnv* env,
                                         uint32_t target_sdk_version,
                                         jobject class_loader,
                                         ApiDomain api_domain,
                                         bool is_shared,
                                         const std::string& dex_path,
                                         jstring library_path_j,
                                         jstring permitted_path_j,
                                         jstring uses_library_list_j);
  NativeLoaderNamespace* FindNamespaceByClassLoader(JNIEnv* env,
                                                     jobject class_loader);
  ...
};
```

### 18.9.4 API 域

库根据其分区（partition）组织成 API 域（API domain）：

```
// art/libnativeloader/library_namespaces.h, lines 52-57
using ApiDomain = enum {
  API_DOMAIN_DEFAULT = 0,  // Ordinary apps
  API_DOMAIN_VENDOR = 1,   // Vendor partition
  API_DOMAIN_PRODUCT = 2,  // Product partition
  API_DOMAIN_SYSTEM = 3,   // System and system_ext partitions
};
```

### 18.9.5 具名命名空间

定义了几个众所周知的命名空间名称：

```
// art/libnativeloader/library_namespaces.h, lines 41-48
constexpr const char* kVendorNamespaceName = "sphal";
constexpr const char* kProductNamespaceName = "product";
constexpr const char* kVndkNamespaceName = "vndk";
constexpr const char* kVndkProductNamespaceName = "vndk_product";
```

`sphal`（SP-HAL）命名空间包含实现同一进程 HAL（硬件抽象层，Hardware Abstraction Layer）的供应商库（例如 GPU 驱动、编解码器实现）。

### 18.9.6 为应用创建命名空间

当应用的类加载器首次需要加载原生库时，`LibraryNamespaces::Create()` 会创建一个新的链接器命名空间，并具备以下属性：

1. **搜索路径（Search paths）** -- 可以从中加载库的目录（例如，应用的原生库目录）。
2. **许可路径（Permitted paths）** -- 该命名空间被允许访问的目录（比搜索路径更宽泛）。
3. **链接（Links）** -- 到其他命名空间的连接，允许从这些命名空间加载库（例如，连接到平台命名空间以访问 NDK 库）。
4. **共享标志（Shared flag）** -- 是否为共享命名空间（对其他命名空间可见）。
5. **目标 SDK 版本（Target SDK version）** -- 较低版本的应用出于向后兼容性可以访问更多库。

### 18.9.7 APEX 命名空间

APEX 模块拥有自己的链接器命名空间，由其 APEX 名称标识。`FindApexNamespace()` 函数将原生库的位置解析到相应的 APEX 命名空间：

```
// art/libnativeloader/native_loader.cpp, lines 84-98
std::optional<NativeLoaderNamespace> FindApexNamespace(
    const char* caller_location) {
  std::optional<std::string> name =
      nativeloader::FindApexNamespaceName(caller_location);
  if (name.has_value()) {
    Result<NativeLoaderNamespace> ns =
        NativeLoaderNamespace::GetExportedNamespace(
            name.value(), /*is_bridged=*/false);
    return ns.value();
  }
  return std::nullopt;
}
```

### 18.9.8 公共库

应用可访问的库集由以下文件定义：

- `/system/etc/public.libraries.txt` -- 系统公共库
- `/vendor/etc/public.libraries.txt` -- 供应商公共库
- 运行时检测到的 NDK 库列表

`public_libraries.cpp` 文件管理这些列表，并提供给命名空间配置使用。

### 18.9.9 原生桥接集成

当在原生桥接（native bridge）下运行时（例如，用于 ISA（指令集架构）转换，如 ARM-on-x86），`libnativeloader` 会创建“桥接（bridged）”命名空间，通过原生桥接来路由库加载：

```
// art/libnativeloader/native_loader.cpp, line 89
Result<NativeLoaderNamespace> ns =
    NativeLoaderNamespace::GetExportedNamespace(
        name.value(), /*is_bridged=*/false);
```

`is_bridged` 参数控制命名空间是使用原生桥接还是直接链接器。

### 18.9.10 库加载流程

当在 Java 中调用 `System.loadLibrary("foo")` 时，会发生以下序列：

```mermaid
sequenceDiagram
    participant Java as Java Code
    participant Runtime as Runtime
    participant NL as NativeLoader
    participant NS as LibraryNamespaces
    participant Linker as Dynamic Linker

    Java->>Runtime: System.loadLibrary("foo")
    Runtime->>Runtime: Resolve library name<br/>("foo" -> "libfoo.so")
    Runtime->>NL: OpenNativeLibrary()
    NL->>NS: FindNamespaceByClassLoader()
    alt Namespace exists
        NS-->>NL: Return existing namespace
    else Namespace not found
        NL->>NS: Create() new namespace
        NS->>Linker: android_create_namespace()
        NS->>Linker: Configure links
        NS-->>NL: Return new namespace
    end
    NL->>Linker: android_dlopen_ext()<br/>with namespace
    Linker-->>NL: Handle or error
    NL->>Runtime: Call JNI_OnLoad()
    Runtime-->>Java: Library loaded
```

关键点：

1. 库名称根据类加载器的库搜索路径解析为完整路径。
2. 为类加载器创建（或找到）一个链接器命名空间。
3. 库在该命名空间内加载，从而限制它可以访问的其他库。
4. 调用 `JNI_OnLoad` 以允许库注册原生方法。

### 18.9.11 错误处理

常见的原生库加载错误：

| 错误 | 原因 |
|-------|-------|
| `UnsatisfiedLinkError: dlopen failed: library not found` | 库不在搜索路径中 |
| `UnsatisfiedLinkError: dlopen failed: namespace isolation` | 库被命名空间规则阻止 |
| `UnsatisfiedLinkError: JNI_ERR returned from JNI_OnLoad` | 库的 JNI_OnLoad 失败 |
| `UnsatisfiedLinkError: No implementation found` | 原生方法未注册 |

调试提示：

- 检查 `adb logcat -s linker` 获取详细的链接器错误
- 检查 `adb logcat -s nativeloader` 查看命名空间解析
- 使用 `adb shell linkerconfig --dump` 查看命名空间配置

### 18.9.12 命名空间链接

命名空间链接是一种机制，通过它一个链接器命名空间可以访问另一个命名空间中的库。链接是方向性的，并指定哪些库可以被访问：

```mermaid
flowchart LR
    A["App Namespace\n(classloader-namespace)"] -->|"public libs"| B["Default\nNamespace"]
    A -->|"NDK libs\n(libc.so, libm.so, ...)"| C["Platform\nNamespace"]
    A -->|"if vendor app"| D["Vendor\nNamespace (sphal)"]
    A -->|"VNDK libs"| E["VNDK\nNamespace"]
    F["APEX Namespace\n(com_android_art)"] -->|"ART libs"| B
```

关键链接规则：

- **应用到平台**：应用只能链接到 `public.libraries.txt`（NDK 稳定集）中列出的库。
- **应用到供应商**：只有供应商应用（位于 `/vendor` 或 `/oem`）才能访问供应商特有的库。
- **平台到 APEX**：平台命名空间拥有通往 APEX 命名空间的链接，以访问模块特有的库。
- **跨 APEX**：APEX 模块可以通过链接器配置中显式定义的命名空间链接相互访问。

### 18.9.13 目标 SDK 版本的影响

目标 SDK 版本会影响可访问的库：

- 目标 SDK 版本 < 24 的应用可以访问一些历史上可加载的私有库（为了向后兼容）。
- 目标 SDK 版本 >= 24 的应用严格限制只能使用 NDK 稳定集。
- 目标 SDK 版本 >= 28 的应用在访问供应商库方面有额外限制。

这种渐进式强制手段使旧应用仍能运行，同时鼓励新应用只使用稳定 API。

### 18.9.14 测试命名空间行为

`NATIVELOADER_DEFAULT_NAMESPACE_LIBS` 环境变量提供了一个用于测试的旁路机制：

```
// art/libnativeloader/native_loader.cpp, lines 59-77
// NATIVELOADER_DEFAULT_NAMESPACE_LIBS is an environment variable that
// can be used to list extra libraries that libnativeloader will load
// from the default namespace. The libraries must be listed without
// paths, and then LD_LIBRARY_PATH is typically set to the directories
// to load them from.
```

这主要用于在 APEX 环境中通过 `dalvikvm` 执行的 ART 运行测试。

---
## 18.10 ART 调试

ART 通过 JVMTI（JVM Tool Interface）代理、方法跟踪和各种诊断工具提供全面的调试支持。

源码位置：`art/openjdkjvmti/`（JVMTI 实现）、
`art/runtime/debugger.h`（运行时的调试支持）。

### 18.10.1 调试架构

```mermaid
flowchart TD
    A["Debugger\n(Android Studio)"] --> B["adb / jdwp"]
    B --> C["JDWP Protocol"]
    C --> D["ART Runtime\nDebugger Support"]
    D --> E["JVMTI Agent\n(openjdkjvmti)"]
    E --> F["Breakpoints\n(ti_breakpoint.h)"]
    E --> G["Single Stepping\n(ti_method.h)"]
    E --> H["Class Redefinition\n(ti_redefine.h)"]
    E --> I["Heap Inspection\n(ti_heap.h)"]
    E --> J["Thread Control\n(ti_thread.h)"]
    E --> K["Method Tracing\n(ti_method.h)"]
```

### 18.10.2 可调试的运行时状态

运行时支持三种调试状态，定义于
`art/runtime/runtime.h`（第 145-156 行）：

```
// art/runtime/runtime.h, lines 145-156
enum class RuntimeDebugState {
  // No debug features / method tracing
  kNonJavaDebuggable,
  // Method tracing and restricted debug features
  // (redefinition not supported)
  kJavaDebuggable,
  // Full debug features including redefinition
  // (set at startup, never transitions out)
  kJavaDebuggableAtInit
};
```

当调试器连接或方法跟踪开始时，运行时会转换到
`kJavaDebuggable`。这将启用：

- 将已编译代码反优化（Deoptimization）为解释执行
- 方法进入/退出插桩
- 断点插入
- 栈帧检查

### 18.10.3 JVMTI 实现

ART 在 `art/openjdkjvmti/` 中实现了 JVMTI 规范。其实现按能力组织为不同文件：

| 文件 | 能力 |
|------|-----------|
| `ti_breakpoint.h/cc` | 设置/清除断点 |
| `ti_method.h/cc` | 方法进入/退出事件、单步执行 |
| `ti_class.h/cc` | 类加载/准备事件 |
| `ti_redefine.h/cc` | 类重定义（热替换） |
| `ti_heap.h/cc` | 堆遍历、对象标记 |
| `ti_stack.h/cc` | 栈帧检查 |
| `ti_thread.h/cc` | 线程启动/结束事件、挂起 |
| `ti_threadgroup.h/cc` | 线程组枚举 |
| `ti_monitor.h/cc` | 监视器竞争事件 |
| `ti_field.h/cc` | 字段访问/修改事件 |
| `ti_jni.h/cc` | JNI 函数拦截 |
| `ti_search.h/cc` | 类搜索路径操作 |
| `ti_properties.h/cc` | 系统属性访问 |
| `ti_timers.h/cc` | 定时器信息 |
| `ti_dump.h/cc` | 堆转储支持 |
| `ti_allocator.h/cc` | JVMTI 内存分配 |
| `ti_extension.h/cc` | ART 专用的 JVMTI 扩展 |
| `ti_logging.h/cc` | 日志控制 |
| `ti_phase.h/cc` | 虚拟机阶段事件 |

主入口点为 `art/openjdkjvmti/OpenjdkJvmTi.cc`，它实现了包含所有 JVMTI 函数实现的 `JvmtiFunctions` 类。

全局 JVMTI 基础设施：

```
// art/openjdkjvmti/OpenjdkJvmTi.cc, lines 81-83
EventHandler* gEventHandler;
DeoptManager* gDeoptManager;
AllocationManager* gAllocManager;
```

### 18.10.4 断点

断点的工作方式如下：

1. **反优化目标方法** -- 如果方法已有编译代码（JIT 或 AOT），则将其入口点替换为解释器桥接，使方法在解释器中运行。
2. **安装断点回调** -- 解释器在每个 DEX PC 处检查断点，并触发 JVMTI 断点事件。
3. **通知代理** -- 调用 JVMTI 事件回调，传入线程、方法和位置信息。

### 18.10.5 类重定义

ART 通过 JVMTI 的 `RedefineClasses` 函数（`art/openjdkjvmti/ti_redefine.h`）支持结构性类重定义（热替换）。这使得 Android Studio 的“Apply Changes”功能可以在不重启应用的情况下修改类。

重定义过程如下：

1. 对照旧类验证新类定义。
2. 创建新的 `ArtMethod` 和 `ArtField` 数组。
3. 使用新定义更新 `mirror::Class` 对象。
4. 使受影响方法的所有编译代码失效。
5. 将旧方法标记为“过时”，以便栈帧仍可引用它们。

### 18.10.6 方法跟踪

ART 通过 `Trace` 类（`art/runtime/trace.h`）支持方法跟踪。提供两种跟踪机制：

1. **方法跟踪** -- 记录方法进入/退出事件，并附带时间戳。输出格式与 Android Studio 的 CPU 分析器兼容。

2. **基于采样的性能分析（Sample-based profiling）** -- 定期采样运行线程的调用栈，以生成统计性的性能剖析。

跟踪可通过以下方式启用：

- 在 Java 代码中调用 `Debug.startMethodTracing()`
- 通过命令行执行 `am profile start <process> <file>`
- JVMTI 方法进入/退出事件

### 18.10.7 基于信号的诊断

ART 安装了用于诊断的信号处理器：

- **SIGQUIT** -- 将线程栈、GC 信息和锁状态转储到 logcat。这是 ANR（Application Not Responding）跟踪背后的机制。由 `SignalCatcher` 线程处理。

- **SIGSEGV** -- `FaultHandler` 会检查段错误，以判断其属于以下哪种情况：
  - 托管堆上的空指针解引用（抛出 `NullPointerException`）
  - 栈溢出（抛出 `StackOverflowError`）
  - 隐式挂起检查（用于 GC 挂起）
  - 真正的崩溃（转发给默认处理器）

### 18.10.8 dexdump 与 oatdump

ART 提供了用于检查已编译产物的命令行工具：

- **dexdump**（`art/dexdump/`） -- 以人类可读的格式转储 DEX 文件内容。
- **oatdump**（`art/oatdump/`） -- 转储 OAT 文件内容，包括 OAT 头、编译方法元数据和反汇编的本机代码。

### 18.10.9 imgdiag

`imgdiag` 工具（`art/imgdiag/`）将运行进程中引导镜像（boot image）页的内存视图与磁盘上的引导镜像进行比较，以识别脏页。这对于测量运行时引导镜像修改的内存开销非常有用。

### 18.10.10 Perfetto 集成

ART 与 Perfetto（`art/perfetto_hprof/`）集成以进行堆分析。配置后，ART 可以将堆快照输出到 Perfetto 跟踪，从而可以使用 Perfetto UI 进行分析。

### 18.10.11 ART 指标

ART 通过其指标框架（`art/libartbase/base/metrics/metrics.h`）收集运行时指标。指标包括：

- GC 暂停时间和持续时间
- JIT 编译次数和耗时
- 类验证时间
- 方法解析时间
- 代码缓存使用量
- 堆大小和利用率

这些指标通过 statsd 上报，用于大规模的设备群体监控。

### 18.10.12 诊断命令

ART 响应一系列可从主机触发的诊断命令：

#### SIGQUIT 线程转储

向进程发送 SIGQUIT（信号 3）将触发完整的线程转储：

```bash
adb shell kill -3 <pid>
# Output written to /data/anr/traces.txt or logcat
```

转储内容包括：

- 所有 Java 线程栈，附带行号
- 线程状态（Runnable、Waiting、Sleeping 等）
- 锁信息（哪些线程持有哪些监视器）
- GC 统计信息
- JIT 编译统计
- 堆摘要
- 类加载器信息
- 已加载的本机库列表

#### dumpsys meminfo

```bash
adb shell dumpsys meminfo <pid>
```

显示 ART 特定的内存细分：

- **Java Heap** -- 托管堆上的对象
- **Native Heap** -- 本机分配（malloc）
- **Code** -- 编译后的代码（OAT、JIT）
- **.art mmap** -- 引导镜像和应用镜像的内存映射
- **.dex mmap** -- DEX 文件映射
- **.oat mmap** -- OAT 文件映射
- **.so mmap** -- 本机库映射

#### ART 专用系统属性

| 属性 | 作用 |
|----------|--------|
| `dalvik.vm.heapsize` | 最大堆大小 |
| `dalvik.vm.heapgrowthlimit` | 默认堆增长限制 |
| `dalvik.vm.heapmaxfree` | GC 前的最大空闲字节数 |
| `dalvik.vm.heapminfree` | GC 后的最小空闲字节数 |
| `dalvik.vm.heaptargetutilization` | GC 目标利用率 |
| `dalvik.vm.usejit` | 启用/禁用 JIT |
| `dalvik.vm.usejitprofiles` | 启用配置文件保存 |
| `dalvik.vm.jitthreshold` | JIT 编译阈值 |
| `dalvik.vm.dex2oat-threads` | dex2oat 线程数 |
| `dalvik.vm.image-dex2oat-threads` | 引导镜像编译线程数 |
| `dalvik.vm.check-jni` | 启用 CheckJNI |
| `dalvik.vm.extra-opts` | 额外的虚拟机选项 |
| `persist.device_config.runtime_native.usap_pool_enabled` | USAP 池 |

### 18.10.13 运行时插桩

`Instrumentation` 类（`art/runtime/instrumentation.h`）提供了方法进入、方法退出和分支事件的钩子。插桩是以下功能的基础：

- 方法跟踪
- 代码覆盖率
- 性能分析
- 调试器支持

当插桩处于活动状态时，已编译的代码会被反优化为解释执行，以便在每个方法边界处触发插桩回调。

### 18.10.14 反优化

反优化（Deoptimization）是从编译代码执行切换到解释执行的过程。这在以下情况下需要：

- 在已编译的方法中设置了断点
- 重新定义了类，而已编译代码仍在引用它
- CHA（Class Hierarchy Analysis）假设失效
- 启用了插桩

`DeoptimizationKind` 枚举（`art/runtime/deoptimization_kind.h`）定义了反优化发生的原因：

- `kFullFrame` -- 完整帧反优化
- `kOsr` -- 与 OSR 相关的反优化
- `kJitSameTarget` -- JIT 编译的代码需要更新
- 以及其他几种特定场景的类型

### 18.10.15 隐藏 API 限制

ART 强制限制对非 SDK（隐藏）API 的访问。当应用尝试使用隐藏 API（通过反射或 JNI）时，ART 会检查该 API 的限制级别：

- **Whitelist** -- 始终可访问
- **Light greylist** -- 可访问但会生成日志警告
- **Dark greylist** -- 仅面向较旧 SDK 版本的应用可访问
- **Blacklist** -- 始终阻止，会抛出异常

隐藏 API 数据存储在 DEX 文件的 `HiddenapiClassData` 部分（参见第 18.2.8 节），并在反射和 JNI 方法解析时进行检查。

### 18.10.16 ART 测试基础设施

ART 测试套件（`art/test/`）是 AOSP 中最全面的测试套件之一，包含：

- **JNI 测试** -- 验证 JNI 函数正确性
- **GC 测试** -- 对垃圾收集器进行压力测试
- **编译器测试** -- 验证优化正确性
- **DEX 验证器测试** -- 确保格式错误的 DEX 文件被拒绝
- **JVMTI 测试** -- 测试调试和性能分析功能
- **运行时测试** -- 测试类加载、异常处理、线程

测试在主机和目标设备上均可运行，并且许多测试同时包含 Java 组件和原生（C++）组件。

### 18.10.17 ART 守护进程（artd）

`artd` 服务（`art/artd/`）是一个系统服务，代表包管理器管理 dex 优化操作。它提供了 Binder 接口，用于：

- 为特定包触发 dex 优化
- 查询包的优化状态
- 管理配置文件（合并、删除、快照）
- 执行后台 dex 优化（bg-dexopt）

`artd` 替代了之前嵌入在包管理器中的旧版进程内 dex 优化逻辑，提供了更好的隔离性和可测试性。

### 18.10.18 dexoptanalyzer

`dexoptanalyzer` 工具（`art/dexoptanalyzer/`）判断 DEX 文件是否需要优化。它会检查：

- 当前的编译器过滤器（compiler filter）
- 配置文件是否已更改
- 引导类路径（boot classpath）是否已更新
- OAT 文件是否仍然有效

包管理器和 `artd` 使用此工具来决定是否需要调用 `dex2oat`。

---
## 18.11 Android 17 变化

Android 17 的 ART 模块带来了一组聚焦的运行时、编译器和 GC 变化。这些变化没有一项改动前文描述的架构，但有若干涉及了前文小节引用的数据结构和代码路径，因此本节将它们与其源码引用一并列出。

### 18.11.1 Pantherlake x86 ISA 变体 (AVX2)

ART 的 x86 后端在编译期不会通过 `CPUID` 探测 CPU；而是接收一个 *命名变体* —— 类似于编译器的 `-march=` / `-mtune=` 目标 —— 并将该名称映射到一组固定的指令集特性。可识别的变体列表，以及每个变体所隐含的特性，位于 `art/runtime/arch/x86/instruction_set_features_x86.cc`。因此，让 ART 了解一个新的 CPU 代际，只需将其名称添加到 `x86_known_variants` 中，并在它符合的各个特性数组中列出即可。

**什么是 `pantherlake`。** Panther Lake 是 Intel 的客户端（消费/移动）CPU 代际 —— 比 ART 列表中已有的 Kaby Lake 和 Alder Lake 部件更新。对 ART 而言，一个显著事实是其向量 ISA：与其它 Intel *客户端* 芯片一样，它提供 AVX 和 AVX2，但不提供面向服务器的 AVX-512，这也正是其条目停在 AVX2 而非声明 AVX-512 特性的原因。ART 关注名称的原因在于代码生成：当编译目标为 x86-64 —— Android 模拟器、x86 Chromebook 及其它 x86 形态 —— 指定 `pantherlake` 会告诉 `dex2oat` 和优化编译器 CPU 的确切特性集，从而生成更宽的向量化代码，而非保守地假设一颗基线 x86 芯片。Android 17 将其添加为已知变体：

```cpp
// art/runtime/arch/x86/instruction_set_features_x86.cc
static constexpr const char* x86_known_variants[] = {
    // ... atom, silvermont, goldmont, goldmont-plus, tremont, kabylake, alderlake
    "pantherlake",
    nullptr,
};
```

由于 `pantherlake` 被列入 `x86_variants_with_avx2`，`X86InstructionSetFeatures::FromVariant("pantherlake", ...)` 会返回一套 `HasAVX2()` 为真的特性集（同时包含 SSSE3, SSE4.1, SSE4.2, AVX 和 POPCNT）—— 特性字符串为 `ssse3,sse4.1,sse4.2,avx,avx2,popcnt`（位图 `63`）。单元测试 `X86FeaturesFromPantherlakeVariant` (`art/runtime/arch/x86/instruction_set_features_x86_test.cc`) 对 32 位 `kX86` 和 64 位 `kX86_64` 指令集均断言这一结果。这使得 `pantherlake` 与 `kabylake` 及 `alderlake` 并列，成为 ART 在 AVX2 层级识别的仅有的三个变体；它所知道的更早 Atom、Silvermont、Goldmont 和 Tremont 家族则止步于 SSE4.2，无 AVX 或 AVX2。AVX2 位在特性位图中的位置为 4（`kAvx2Bitfield = 1 << 4`，`art/runtime/arch/x86/instruction_set_features_x86.h` 第 141 行）；Android 17 中一处修正纠正了该位位置，使 x86 特性的位图编码可正确往返。

### 18.11.2 x86-64 上的 AVX2 向量化

检测到 AVX2 后，优化编译器会将其 SIMD 代码生成从 128 位 XMM 寄存器扩展为 256 位 YMM 寄存器。决策在 `CodeGeneratorX86_64::GetSIMDRegisterWidth()` 中做出：

```cpp
// art/compiler/optimizing/code_generator_x86_64.cc
size_t CodeGeneratorX86_64::GetSIMDRegisterWidth() const {
  return GetInstructionSetFeatures().HasAVX2()
             ? 4 * kX86_64WordSize    // 32 字节，256 位 YMM
             : 2 * kX86_64WordSize;   // 16 字节，128 位 XMM
}
```

`4 * kX86_64WordSize` 为 32 字节（256 位 YMM）；没有 AVX2 时宽度为 `2 * kX86_64WordSize`（16 字节，128 位 XMM）。循环向量化器在决定一个向量操作打包多少条数据通道时会读取此宽度：`HLoopOptimization::TrySetVectorType()` 对 x86 和 x86-64 情况计算通道数为 `simd_register_size_ / DataType::Size(type)`（`art/compiler/optimizing/loop_optimization.cc` 第 2161-2219 行），并将其传递给 `TrySetVectorLength()`，后者仅存储并验证结果，因此在一个 AVX2 目标上，`float`/`int` 循环每次迭代处理八个元素而非四个。Android 17 为 x86-64 添加了基于 AVX2 的向量化路径；`art/compiler/optimizing/code_generator_vector_x86_64.cc` 中对应的向量发射器通过 `GetInstructionSetFeatures().HasAVX2()` 进行分支，以生成 YMM 形式的指令。

```mermaid
graph TD
    A[检测到 x86-64 指令集] --> B{HasAVX2()?}
    B -- 是 --> C[simd_register_size = 32 字节<br/>256-bit YMM 寄存器]
    B -- 否 --> D[simd_register_size = 16 字节<br/>128-bit XMM 寄存器]
    C --> E[循环向量化器每次迭代<br/>处理 8 个 int/float 元素]
    D --> F[循环向量化器每次迭代<br/>处理 4 个 int/float 元素]
    E --> G[code_generator_vector_x86_64.cc<br/>生成基于 YMM 的向量指令]
    F --> H[生成基于 XMM 的向量指令]
```

### 18.11.3 DEX 容器格式 (V41)

18.2.1 节介绍了 `HeaderV41` 扩展与容器概念。Android 17 是 V41 容器格式在整个工具链中成熟的版本：

- **加载器与验证器**：`DexFile::kDexContainerVersion = 41` 控制容器处理逻辑（`art/libdexfile/dex/dex_file.h` 第 112 行）。加载器将任何版本 `>= 41` 的非主 DEX 作为容器条目打开，并验证最后一个条目的结束位置与容器末尾匹配（`art/libdexfile/dex/dex_file_loader.h` 第 113 和 213 行）。合入了两处加固修复：验证器会拒绝其声明的 `container_size_` 超出实际映射大小的文件头；加载器现在忽略容器之后的任何冗余字节，因此一个普通 `.dex` 必须恰好包含一个容器。
- **配置文件**：容器可将原本的 `classes.dex`、`classes2.dex`，... 打包为单个 zip 条目，因此 zip 条目名称不再是唯一的配置文件键。`ProfileCompilationInfo::GetProfileDexFileBaseKey()` 会将 V41 容器的 DEX 文件切换为扁平索引语法（`base.apk!1`、`base.apk!2`，...），而非传统的 `base.apk!classes2.dex`，而普通的 multi-dex APK 则保留旧的 zip 条目名称形式（`art/libprofile/profile/profile_compilation_info.cc` 第 645-663 行）。

V41 的推出受到一个发布标志（`RELEASE_USE_DEX_V41`）的阶段控制，该标志在开发期间曾反复开启和关闭才最终确定；无论标志如何，格式以及解析它的运行时代码都已包含在 Android 17 的 ART 模块中，因此接收来自 `dex2oat` 或编译系统生成的 V41 编码 DEX 的设备能正确解析。

### 18.11.4 值类与记录类

`mirror::Class` 携带一个 `class_flags` 位集（`art/runtime/mirror/class_flags.h`），GC 和运行时会查询它以执行快速路径。Android 17 在此处做了两项相关修改。

**值类（新标志）。** 新增一个位标记基于值的类：

```cpp
// art/runtime/mirror/class_flags.h
static constexpr uint32_t kClassFlagValue = 0x00001000;  // value-based 类
```

当验证器发现类上存在 `Ljdk/internal/ValueBased;` 运行时注解时，将为其设置该标志。这受 `value_classes` aconfig 标志（`art/build/flags/art-flags.aconfig`）的控制，因此在标志关闭时无实际作用：

```cpp
// art/runtime/class_linker.cc
if (Runtime::Current()->AreValueClassesEnabled()) {
  // class_flags_ |= kClassFlagValue;
}
```

值类仍属于预览阶段的 Java 特性；目前该标志仅记录此属性（`IsValueClass()` 变为可查询），完整的身份与不可变检查仍有待实现。

**记录类（现被视为“普通”）。** 记录类的检测方式相同 —— `@dalvik.annotation.Record` 注解会触发 `SetRecordClass()`，从而设置 `kClassFlagRecord = 0x00000800`（`art/runtime/mirror/class_flags.h` 第 66 行）。Android 17 的变化在于，设置记录标志时不再 *清除* `kClassFlagNormal`：

```cpp
// art/runtime/mirror/class.cc
void Class::SetRecordClass() {
  // 修改前：SetClassFlags(GetClassFlags() | kClassFlagRecord & ~kClassFlagNormal);
  SetClassFlags(GetClassFlags() | kClassFlagRecord);  // 保留 kClassFlagNormal
}
```

记录是一种语言特性，其唯一的运行时义务是真正的不可变性；对对象扫描而言，其行为与普通类完全相同。通过保持 `kClassFlagNormal` 置位，GC 快速路径（`MarkSweep::ScanObjectVisit`, `Object::FastVisitReferences`）不再需要对 `kClassFlagRecord` 进行特殊处理，只需测试 `kClassFlagNormal` 即可。`kClassFlagRecord` 与 `kClassFlagValue` 均被加入 `kClassFlagPerfettoIgnoredFlags`，以便堆转储工具在对对象种类进行分类时将其屏蔽（`art/runtime/mirror/class_flags.h` 第 96-97 行）。

### 18.11.5 为 CC GC 重新启用 MADV_FREE

当并发复制（Concurrent Copying）收集器回收一块被撤离的区域时，会通过 `ZeroMemory()` 释放后备页面，该函数位于 `art/libartbase/base/mem_map.cc`。对于 *驻留* 页面，该辅助函数使用 `MADV_FREE` 将范围交给内核；只有非驻留页面才使用 `MADV_DONTNEED`：

```cpp
// art/libartbase/base/mem_map.cc: ZeroMemory
if (resident) {
  // 提示内核这部分可被回收
  madvise(reinterpret_cast<void*>(start), size, MADV_FREE);
} else {
  madvise(reinterpret_cast<void*>(start), size, MADV_DONTNEED);
}
```

`MADV_FREE` 比 `MADV_DONTNEED` 开销更低：内核会保持页面映射，仅在内存压力下惰性回收，因此一块被释放后迅速重用的区域可以避免硬缺页和重新清空。该行为此前曾被暂时禁用；Android 17 的提交“Revert 'Temporarily disable MADV_FREE use with CC GC'”将 `MADV_FREE` 恢复为驻留内存回收的默认方式。ART 的区域空间回收通过 `RegionSpace::ZeroAndProtectRegion()` -> `ZeroMemory()` 到达此辅助函数（`art/runtime/gc/space/region_space.cc` 第 396-397 行）。

### 18.11.6 dex2oat 与 17 工具链

上述 Android 17 ART 变化流经 `dex2oat`（18.3 节）时，并未改变其整体结构：

- `dex2oat` 在生成的 OAT/VDEX 中记录目标指令集及其特性；因此在为 `pantherlake` 配置的 x86-64 构建中，它会在优化器可以应用的地方生成感知 AVX2（256 位 YMM）的向量化代码。
- 当编译系统或运行时提供 V41 容器的 DEX 时，`dex2oat` 通过 18.11.3 节描述的同一 `DexFileLoader` 容器路径消费它，并且它读取的配置文件使用容器条目的扁平索引配置文件键。
- 记录类和值类标志在类链接期间被设置（`ClassLinker::VerifyClass` -> `VerifyRecordClass` / `VerifyValueClass`），因此由 `dex2oat` 编译出的 AOT 映像携带与运行时计算相同的 `class_flags`。

这些变化均不更改 OAT/VDEX 文件格式版本或 18.8 节所涵盖的 odrefresh 重编译触发条件。

### 18.11.7 libcore 类库更新至 OpenJDK 25

ART 所执行的 Java 类库 —— `libcore`（项目 `libcore/`，其 `ojluni/` 目录树承载源自 OpenJDK 的 `java.*` 源码）—— 以逐文件更新的方式跟踪上游 OpenJDK，而非整体替换。映射表 `libcore/EXPECTED_UPSTREAM` 为每个 `ojluni` 文件记录其最近一次变基同步的精确上游发行标签。Android 17 将这一跟踪推进，使得最大组文件现在跟随 **OpenJDK 25**（`jdk25u/jdk-25.0.1-ga`）：在约 2,774 个映射文件中，约 1,206 个引用 `jdk-25.0.1-ga` 标签（外加一个用于 `java.lang.foreign.MemoryLayout` 的早期 `jdk-25+26` 构建），使 25 成为最多数版本。libcore 仍有意保持混合状态 —— 还有文件停留在 `jdk21u/jdk-21.0.6-ga`、`jdk17u/jdk-17.0.14-ga`、`jdk11u/jdk-11.0.26-ga`，甚至 `jdk8u` / `jdk7u` 标签上，代表 Android 留有本地差异或尚未变基 —— 因此“OpenJDK 25”描述的是主跟踪点，而非统一基线。此次更新纯粹是类库刷新：它不改变本章所述的 ART 运行时、编译器、GC 或 DEX/OAT 格式，仅改变 `dex2oat` 编译及运行时加载的 `java.*` 源码。

### 18.11.8 分代标记-整理（Mark-Compact）回收

18.5.6 节描述了并发复制（Concurrent Copying）收集器的分代回收（`use_generational_cc_` / `young_gen_` 标志）。18.5.17 节的标记-整理（Mark-Compact）收集器获得了同样的分代处理：一次次 Young GC 仅追踪并整理最近分配的对象，而非整个堆。该特性由 `use_generational_cmc` aconfig 标志和系统属性 `persist.device_config.runtime_native_boot.use_generational_gc` 控制，两者均在 `ShouldUseGenerationalGC()` 中读取：

```cpp
// art/runtime/gc/heap.cc
static bool ShouldUseGenerationalGC(const GcType gc_type) {
  // ...
  if (gc_type == kGcTypeCMC) {
    return Runtime::Current()->AreGenerationalCmcEnabled();
  }
  // ...
}
```

该标志本身是固定的只读属性（`art/build/flags/art-flags.aconfig` 中 `use_generational_cmc` 条目，命名空间 `art_performance`）。当分代 CMC 开启时，`MarkCompact` 保持 `use_generational_` 为真，并在每次 minor collection 时翻转 `young_gen_`（`art/runtime/gc/collector/mark_compact.cc` 第 508-511 行，524-525 行）；`GetGcType()` 已为收集器返回 `kGcTypeSticky`（`art/runtime/gc/collector/mark_compact.h` 第 69 行）。

与只有两代的分代 CC 方案不同，分代 CMC 跟踪三个代，且按年龄而非仅存活一次来晋升：

```cpp
// art/runtime/gc/collector/mark_compact.h
// 三个连续代：young, mid, old
uint8_t* young_gen_end_;  // 年轻代结束
uint8_t* mid_gen_end_;    // 中年代结束
uint8_t* old_gen_end_;    // 年老代结束
```

老年代不被整理；`mid_gen_end_` 指针在标记阶段将年轻代与中年代隔离，并在周期结束时变为 `old_gen_end_`。卡片表（18.5.10 节）标识持有指向更年轻代引用的老年代对象，使得 minor GC 无需重新扫描整个堆。

### 18.11.9 静态不能通过反射写入

在 Android 17 之前，应用可以通过反射（`Field.setAccessible(true)` 后跟 `Field.set(...)`）或 JNI（`SetStatic<Type>Field`）覆盖一个 `static final` 字段。对于目标 SDK 为 37 的应用（`SdkVersion::kC`，`art/libartbase/base/sdk_version.h` 第 44 行），ART 现在以 `IllegalAccessException` 拒绝这些写入。开关是目标 SDK 版本，因此现有二进制文件在重新编译为新目标之前仍能正常工作。

该决策位于 `ArtField::IsUnmodifiable()`，对于目标 Android B（SDK 36）或更早的应用，会提前返回：

```cpp
// art/runtime/art_field.cc
bool ArtField::IsUnmodifiable() const {
  if (Runtime::Current()->GetTargetSdkVersion() < SdkVersion::kC) {
    return false;  // 旧应用不受影响
  }
  // ...
}
```

对于目标 SDK 37 或更高的应用，该方法对普通的 `static final` 字段返回 true，反射路径会抛出异常：

```cpp
// art/runtime/reflection.cc
static void SetFieldValue(...) {
  if (f->IsUnmodifiable()) {
    ThrowIllegalAccessException(...);
    return;
  }
  // ...
}
```

JNI 路径也执行相同规则。`JNI::SetStaticField` 会经过 `EnsureModifiable()`，后者调用 `RecordModificationAttempt()`，然后在 `IsUnmodifiable()` 成立时中止写入（`art/runtime/jni/jni_internal.cc` 第 1653-1683 行）。保留两个例外：受写保护的 `System.in` / `out` / `err` 字段（仅通过 `System.setIn/setOut/setErr` 可修改），以及 Java 可调试运行时下的类重定义，Android Studio 依赖该能力进行热替换字段。目标 SDK 37 及以上的应用还失去了修改 `static final` 字段类型为 `MethodHandle`、`VarHandle`、`Atomic*FieldUpdater` 或 `Unsafe` 的能力，即使普通字段仍可写（`art/runtime/art_field-inl.h` 第 536-552 行）。每次尝试会增加一个运行时度量指标 —— 对引导类路径字段为 `BcpStaticFinalFieldOverwrite`，对应用字段为 `AppStaticFinalFieldOverwrite` —— 以便平台衡量还有多少应用仍依赖旧有行为。
## 18.12 原生 Rust Zygote（zygote_next）

Android 17 提供了一个用 Rust 从头编写的、全新的 Zygote 进程实现。它位于独立的顶层项目 `system/zygote/` 中，并构建出名为 `zygote_next` 的守护进程二进制文件（`system/zygote/zygote/Android.bp` 中的 `rust_binary { name: "zygote_next" }` 目标）。整个实现由几个 crate 组成，大约有 9,000–10,000 行 Rust 代码，是一个用于替代第 18.1.4 节中描述的经典 C++/Java Zygote（以及 `frameworks/base/cmds/app_process` 中的启动器）的实验性方案。本节将解释它是什么、它与经典 Zygote 在结构上有何不同，以及——重要的是——它的限流机制，因为它并非 Android 17 的默认进程启动器。

### 18.12.1 为什么要有原生 Rust Zygote

经典 Zygote 是一个 Java 类（`ZygoteInit` / `frameworks/base/core/java/com/android/internal/os/Zygote*`），由原生 `app_process` 运行器启动，后者内嵌 ART 运行时并运行 `com.android.internal.os.ZygoteInit` 的主函数。它的 fork、文件描述符清理、权能（capability）放弃、SELinux/UID 转换等操作一部分用 Java 实现，另一部分通过 C++ JNI 辅助函数实现。这部分代码对安全性至关重要——它以 root 身份运行并精确决定应用进程将继承什么——而且正是这类涉及指针和系统调用的代码最容易出现 C++ 内存安全性 bug。

原生 Zygote 对这部分逻辑用 Rust 进行了重写，其三个明确的原因在项目结构（`system/zygote/README.md`）中均有体现：

- **内存安全性。** 最底层的 crate `zygote-sys`（`system/zygote/zygote-sys/`）是唯一的 `unsafe` FFI 边界，将原始的 `libc`/Linux 系统调用（`fork`、`clone3`、`setresuid`/`setresgid`、`prctl`、`epoll_wait`、socket 调用）以及 Android 特有的辅助函数（SELinux 上下文、cpuset 策略）包装成安全的、返回 `Result` 的 Rust API。在其之上的所有逻辑——服务循环、孵化逻辑以及 `child_process.rs` 中的权能/rlimit 处理——全部是安全的 Rust 代码。
- **启动与资源占用。** 原生守护进程避免了仅为运行启动器逻辑而嵌入一个完整管理运行时的情况；`zygote_next` 二进制文件会预加载共享库然后 fork，而不是启动 ART 来运行 Java 孵化代码。
- **可维护性。** 安全性关键的文件描述符允许列表是 `system/zygote/zygote/src/species/android_native.rs` 中的数据表，并附有对每个条目明确的审查动作，而不是散落的命令式检查。

这并非要取代 ART 运行时本身：孵化出的 Android 应用进程仍然需要管理运行时、启动映像以及第 18.1 节到第 18.6 节涵盖的类预加载。原生 Zygote 替代的是*进程创建与特化机制*，而非 ART。

### 18.12.2 物种（Species）与亚种（Subspecies）模型

经典 Zygote 内置了一种“被 fork 的对象”的固定概念（即一个托管应用进程），并附加了一些特例（system_server fork、app-zygote、WebView Zygote）。原生 Zygote 通过 `Species` 特征（trait）（`system/zygote/zygote/src/species.rs`）将这种多样性抽象出来。一个物种（species）是一组回调，它决定了特定类型的子进程要预加载什么、允许继承哪些文件描述符和套接字，以及最终如何将控制权交给新进程（`gestate` 方法，该方法永不返回）。

Android 17 中实现的物种由 `SpeciesTag`（`system/zygote/zygote/src/species.rs`）进行标记：

- `AndroidNative`（`"android-native-app"`，位于 `system/zygote/zygote/src/species/android_native.rs`）——生成普通 Android 应用进程的物种。`zygote_next.rc` 服务使用 `--species android-native-app` 参数启动的就是该物种。
- `LibApp`（`"lib-app"`，位于 `system/zygote/zygote/src/species/lib_app.rs`）——加载一个导出 `zygote_entry` 符号的共享库并将控制权交给它；用于原生、非托管的负载。
- `Mock`（`"mock"`）——仅用于测试的物种。

**亚种（Subspecies）** 是原生 Zygote 中与经典*子 Zygote*（app-zygote / per-app-zygote 和 WebView Zygote）等价的概念。服务器不是直接 fork 出一个立即变为应用的子进程，而是可以 fork 出一个子进程，该子进程本身成为一个绑定到自身套接字的新 Zygote 服务器，准备好以一个受限的配置文件来孵化更多进程。这由 `SpawnSubspecies` 消息驱动，并通过 `Server::handle_message_spawn_subspecies` -> `Server::re_initialize_as_subspecies`（`system/zygote/zygote/src/server.rs`）进行处理，这个过程会重置文件描述符注册表并重新绑定子服务器的 epoll 循环和信号处理。`SpawnSubspeciesAndroidNative` 负载携带了该亚种将强制实施的受限库路径、UID/GID 区间以及预加载函数——这与经典 app-zygote 在限制沙箱化进程时所扮演的角色相同。

下图展示了原生 Zygote 的物种 fork 模型，以及亚种如何成为第二个服务器。

```mermaid
flowchart TD
    Init["init starts<br/>zygote_next (disabled by default)"] --> Server["zygote_next Server<br/>(species: android-native-app)"]
    Server -->|"preload libraries"| Server

    SS["system_server / framework<br/>(NativeZygoteProcess client)"] -->|"Spawn (FlatBuffers)"| Server
    SS -->|"SpawnSubspecies (FlatBuffers)"| Server

    Server -->|"fork() + Species::gestate()"| App1["App process<br/>(AndroidNative species)"]
    Server -->|"fork() + re_initialize_as_subspecies()"| Sub["Subspecies server<br/>(own socket, restricted profile)"]

    Sub -->|"fork() + gestate()"| App2["Sandboxed child process"]
```

### 18.12.3 FlatBuffers 命令 IPC

经典 Zygote 命令协议是在一个 `stream` 类型的 `LocalSocket` 上写入的、以换行符分隔的文本参数列表（`system/core/rootdir/init.zygote64.rc` 中的 `socket zygote stream 660 root system` 行，底层为 `LocalServerSocket`）；而新的 `zygote_next` 则使用 `seqpacket` 套接字。原生 Zygote 用类型化、采用 FlatBuffers 编码的命令协议取代了上述协议。其模式定义位于 `system/zygote/zygote-messages/schemas/messages.fbs`，并被编译为 `zygote-messages` crate（`system/zygote/zygote-messages/`）中的 Rust 绑定。

根类型是一个包装了 `Message` 联合体的 `Parcel`。联合体成员构成了完整的命令词汇：`IdentityQuery` / `IdentityQueryResponse`（询问服务器所属的物种/架构）、`Spawn` 和 `SpawnSubspecies`（带有一个 `SpawnCommon`，其中包含 UID/GID、权能、rlimit、SELinux `se_info` 以及调度优先级，外加一个 `SpawnPayload` 联合体，用于选择 `SpawnAndroidNative`、`SpawnSubspeciesAndroidNative`、`SpawnLibApp` 或 `SpawnMock`）、`SpawnResponse`（孵化的 PID），以及用于进程内省的 `Stat` / `StatResponse`。

在框架侧，客户端是 `NativeZygoteProcess`（`frameworks/base/core/java/android/os/NativeZygoteProcess.java`），它是一个 `IZygoteProcess` 实现，负责连接到 `zygote_next` 的 seqpacket 套接字，并调用 `frameworks/base/core/jni/android_os_NativeZygoteProcess.cpp` 中的 JNI 方法。JNI 层构建 FlatBuffer（`CreateSpawnParcel`）并将其写入套接字；该文件中关于 `RESPONSE_DATA_BUF_SIZE` 必须与 `system/zygote/zygote-messages/src/lib.rs` 中的 `MESSAGE_BUFFER_SIZE` 保持同步的注释表明，两侧共享同一个模式。服务器的 `epoll` 循环将每条解码的 `Message` 分发出去（`Server::run`，位于 `system/zygote/zygote/src/server.rs`）：响应 `IdentityQuery`，触发 `Spawn`/`SpawnSubspecies` 时会执行 `fork()`，随后执行 `child_process::re_initialize`，并最终调用 `Species::gestate`（用于应用）或 `re_initialize_as_subspecies`（用于亚种服务器）。

### 18.12.4 与经典 Zygote 及启动流程的关系

原生 Zygote 复用了与第 18.1.4 节描述的经典模型相同的 fork-并-特化思想：一个长期存活的服务器预加载一次共享资源，然后为每个进程 `fork()` 一个子进程并重新初始化它（移除权能边界集、设置辅助组、设置 rlimit、`setresgid` 到目标 GID、在仍为特权态时——UID 变更前——应用 seccomp 过滤器，然后 `setresuid` 到目标 UID 并覆写权能集——见 `system/zygote/zygote/src/child_process.rs` 中的 `child_process::re_initialize`）。上述机制几乎与 Java 中的 `Zygote.forkAndSpecialize` 路径一一对应，但文件描述符的清理由每个物种的允许列表来驱动，而非依赖经典的 `ZygoteCommandBuffer` 参数解析。

区别在于启动连线和进程选择使用哪个 Zygote 的方式：

- **启动顺序（交叉参考第 4 章，启动与初始化）。** 经典主 Zygote 在启动早期由一个 init `.rc` 服务启动。原生 Zygote 的服务 `zygote_next` 在 `system/zygote/zygote/zygote_next.rc` 中被标记为 `disabled`，仅当属性 `persist.zygote.zygote_next.start_on_boot` 为 `true` 时才会在稍后自动启动；否则，它会在首次请求原生进程时按需启动。Init 服务顺序和属性触发的启动相关内容见第 4 章。
- **system_server（交叉参考第 20 章，system_server）。** 经典 Zygote 仍会如第 20 章所述 fork 出 `system_server`；原生 Zygote 在 Android 17 中并未改变这条路径。原生 Zygote 的*亚种* 是子/应用 Zygote 的对应物，而非 system_server 的对应物。
- **选择由标志门控。** `Process.start` 仅在 aconfig 标志 `android.os.Flags.nativeFrameworkPrototype()` 被启用*且* 每个进程的 `ZYGOTE_POLICY_FLAG_NATIVE_PROCESS` 策略位被设置时（`frameworks/base/core/java/android/os/Process.java` 中的 `isNative` 计算），才会选择原生路径；否则将回退到经典的 `ZygoteProcess`。

### 18.12.5 Android 17 中的默认状态与标志门控状态

原生 Rust Zygote 在 Android 17 中是**实验性的，并且默认关闭**。这一事实在三个层面都有保持一致：

- init 服务 `zygote_next` 被声明为 `disabled`（`system/zygote/zygote/zygote_next.rc`）；除非设置了持久化的 opt-in 属性，否则启动时不会有任何东西启动它。
- 控制框架侧的 aconfig 标志 `native_framework_prototype`（位于 `frameworks/base/core/java/android/os/flags.aconfig`）在成品发布配置中实际上被覆盖为 `ENABLED`（`build/release/aconfig/trunk_staging/android.os/native_framework_prototype_flag_values.textproto` 及其 `cp2a` 变体），所以 `nativeFrameworkPrototype()` 会返回 true。阻止 `zygote_next` 用于普通进程的是 `isNative` 计算中的*第二道* 闸门：即每个进程的 `ZYGOTE_POLICY_FLAG_NATIVE_PROCESS` 位。该位仅在确切一个位置被设置（`ActiveServices.java`），并且仅在满足 `nativeFrameworkPrototype() && r.mIsNativeIsolated` 时，其中 `mIsNativeIsolated` 要求 `ServiceInfo.FLAG_NATIVE_SERVICE` 与 `FLAG_ISOLATED_PROCESS` 同时存在——这是一种新的纯原生隔离服务类型。普通应用和 `system_server` 永远不会设置该位，因此它们总是回退到经典的 `ZygoteProcess`。
- Java 客户端带有 `@hide` 注解，并附有仍在向功能对等演进的 TODO 注释（`NativeZygoteProcess.java`），JNI 层也有一个 TODO，内容是一旦 `zygote_next` 在所有形态的设备上使用，就移除其临时 opt-in 逻辑（`android_os_NativeZygoteProcess.cpp`）。

换句话说：第 18.1.4 节中描述的经典 C++/Java Zygote 仍然是 Android 17 的默认进程启动器，而 Rust 编写的 `zygote_next` 是一个面向未来的原型，已启用该功能的构建可以按进程选择加入。它的目标是最终取代经典 Zygote，但在 Android 17 中尚未实现。

---
## 18.13 ART 参考摘要

本节汇总了运行时（Runtime）的跨子系统参考资料：一份串联各组件的数据流图、一张代表性的性能特性表格，以及按版本划分的 ART 版本历史。

### 18.13.1 架构交叉引用

下图展示了典型应用执行过程中 ART 各子系统间的主要数据流：

```mermaid
flowchart TD
    subgraph "Install Time"
        A1["APK\n(classes.dex)"] --> A2["dex2oat"]
        A2 --> A3[".oat\n(native code)"]
        A2 --> A4[".vdex\n(verified DEX)"]
        A2 --> A5[".art\n(app image)"]
    end

    subgraph "Runtime: Class Loading"
        B1["ClassLinker"] --> B2["DexFileLoader"]
        B2 --> B3["DexFile"]
        B1 --> B4["OatFileManager"]
        B4 --> B5["OatFile"]
        B1 --> B6["ClassVerifier"]
        B6 --> B7["VerifierDeps"]
    end

    subgraph "Runtime: Execution"
        C1["Nterp\nInterpreter"] --> C2["JIT\nCompiler"]
        C2 --> C3["JIT Code\nCache"]
        C1 --> C4["Profile\nSaver"]
        C4 --> C5[".prof\nfile"]
        C5 -->|"bg-dexopt"| A2
    end

    subgraph "Runtime: Memory"
        D1["gc::Heap"] --> D2["RegionSpace"]
        D1 --> D3["LargeObjectSpace"]
        D1 --> D4["NonMovingSpace"]
        D1 --> D5["ConcurrentCopying\nCollector"]
        D5 --> D6["CardTable"]
        D5 --> D7["ReadBarrierTable"]
    end

    subgraph "Runtime: Native"
        E1["JavaVMExt"] --> E2["JNIEnvExt"]
        E2 --> E3["LocalRefTable"]
        E1 --> E4["NativeLibraries"]
        E4 --> E5["libnativeloader"]
        E5 --> E6["LinkerNamespace"]
    end

    A3 --> B5
    A4 --> B3
    A5 --> B1
    B1 --> C1
    C1 --> D1
    B1 --> E1
```

### 18.13.2 性能特性

了解 ART 的性能特性有助于开发者做出明智的选择：

| 操作 | 典型延迟 | 备注 |
|-----------|----------------|-------|
| 对象分配（TLAB） | 10-50 ns | 指针递增，线程本地 |
| 对象分配（慢路径） | 100-500 ns | 区域分配 + 可能触发 GC |
| 虚方法调用（已编译） | 5-10 ns | 虚表查找 + 间接调用 |
| 接口方法调用（IMT，无冲突） | 5-15 ns | 哈希 + 间接调用 |
| 接口方法调用（IMT，有冲突） | 20-100 ns | 冲突表中的线性搜索 |
| JNI 调用（标准） | 100-500 ns | 线程状态转换开销 |
| JNI 调用（@FastNative） | 30-100 ns | 减少开销 |
| JNI 调用（@CriticalNative） | 5-20 ns | 几乎达到原生调用速度 |
| 类加载 | 10-100 us | 取决于类复杂度 |
| 类验证 | 50-500 us | 取决于方法数量/复杂度 |
| JIT 基线编译 | 1-10 ms | 每个方法 |
| JIT 优化编译 | 5-50 ms | 每个方法，含内联 |
| 新生代 GC（年轻代 CC） | 总计 1-5 ms，暂停 <1 ms | 分代，并发 |
| 全堆 GC（完整 CC） | 总计 10-100 ms，暂停 1-5 ms | 全堆，并发 |
| dex2oat（speed-profile） | 5-60 秒 | 每个应用，取决于配置文件 |
| dex2oat（引导映像） | 30-120 秒 | 完整引导类路径 |

### 18.13.3 版本历史

ART 在各个 Android 版本中经历了显著演进：

| Android 版本 | ART 变更 |
|----------------|------------|
| 5.0 (Lollipop) | ART 成为默认运行时，取代 Dalvik |
| 6.0 (Marshmallow) | 基于配置文件的编译，改进的 GC |
| 7.0 (Nougat) | 加入 JIT 编译器，采用混合 AOT+JIT 模型 |
| 8.0 (Oreo) | 并发复制（Concurrent Copying）回收器，更快的启动 |
| 9.0 (Pie) | 隐藏 API 限制，紧凑型 DEX |
| 10 | 分代 CC，改进的启动性能 |
| 11 | 面向内存受限设备的优化 |
| 12 | ART 模块（Mainline），odrefresh |
| 13 | 改进的基于配置文件的优化 |
| 14 | 标记-压缩（CMC）回收器，RISC-V 支持 |
| 15 | 持续推广 CMC，改进的 JIT |
| 16 | DEX 容器（V41）基础工作 |
| 17 | 分代标记-压缩（CMC）GC，静态 final 字段不再可通过反射写入，libcore 升级至 OpenJDK 25，Pantherlake x86 变体（AVX2），x86-64 的 AVX2 向量化，V41 容器成熟，值类标志，记录类被视为普通类处理，CC GC 重新启用 MADV_FREE |

供进一步探索的关键源文件：

| 组件 | 文件 |
|-----------|------|
| 运行时单例 | `art/runtime/runtime.h` （1400+ 行） |
| DEX 文件格式 | `art/libdexfile/dex/dex_file.h` |
| DEX 结构 | `art/libdexfile/dex/dex_file_structs.h` |
| dex2oat 驱动 | `art/dex2oat/dex2oat.cc` （2000+ 行） |
| 编译器过滤器 | `art/libartbase/base/compiler_filter.h` |
| JIT 前端 | `art/runtime/jit/jit.h` |
| JIT 代码缓存 | `art/runtime/jit/jit_code_cache.h` |
| 优化编译器 | `art/compiler/optimizing/optimizing_compiler.cc` |
| GC 堆 | `art/runtime/gc/heap.h` |
| CC 回收器 | `art/runtime/gc/collector/concurrent_copying.h` |
| 区域空间 | `art/runtime/gc/space/region_space.h` |
| 页面回收（MADV_FREE） | `art/libartbase/base/mem_map.cc` |
| 类标志 | `art/runtime/mirror/class_flags.h` |
| x86 ISA 特性 | `art/runtime/arch/x86/instruction_set_features_x86.cc` |
| x86-64 SIMD 宽度 | `art/compiler/optimizing/code_generator_x86_64.h` |
| 类链接器 | `art/runtime/class_linker.cc` （11,710 行） |
| JNI VM | `art/runtime/jni/java_vm_ext.h` |
| JNI 环境 | `art/runtime/jni/jni_env_ext.h` |
| OAT 头 | `art/runtime/oat/oat.h` |
| VDEX 格式 | `art/runtime/vdex_file.h` |
| odrefresh | `art/odrefresh/odrefresh.h` |
| libnativeloader | `art/libnativeloader/library_namespaces.h` |
| JVMTI | `art/openjdkjvmti/OpenjdkJvmTi.cc` |

---
## 18.14 动手尝试

### 练习 18.1 -- 检查 DEX 文件

使用 `dexdump` 检查 DEX 文件的内容：

```bash
# Build dexdump if needed
m dexdump

# Dump the header of framework.jar's DEX file
dexdump -f /system/framework/framework.jar 2>&1 | head -50

# Dump a specific class
dexdump -d /system/framework/framework.jar 2>&1 | \
    grep -A 20 "Class descriptor.*android/app/Activity"
```

观察字符串池大小、类型数量、方法数量和类定义。
将头字段与 18.2 节中的 `DexFile::Header` 结构进行对比。

### 练习 18.2 -- 检查 OAT 头元数据

使用 `oatdump` 检查启动镜像的 OAT 头：

```bash
m oatdump

# Dump the boot image OAT header
oatdump --oat-file=/system/framework/arm64/boot.oat --header-only

# Look for the compiler filter, boot classpath, and compilation reason
oatdump --oat-file=/system/framework/arm64/boot.oat --header-only | \
    grep -E "compiler-filter|compilation-reason|bootclasspath"
```

将 `kOatVersion` 与 `art/runtime/oat/oat.h` 中的值进行对比。

### 练习 18.3 -- 观察 JIT 编译

启用 JIT 日志并实时观察编译过程：

```bash
# Enable JIT verbose logging
adb shell setprop dalvik.vm.extra-opts "-verbose:jit"

# Start an app and observe JIT compilations in logcat
adb logcat -s 'art:V' | grep -i jit
```

你应该能看到关于方法编译、模式匹配和代码缓存操作的消息。查找以下内容：

- "JIT compiling" -- 某个方法正在被编译
- "Successfully pattern matched" -- 某个方法被匹配到了快速存根（fast stub）
- "JIT code cache" -- 代码缓存操作

### 练习 18.4 -- 触发并观察 GC

强制执行一次垃圾回收并观察 GC 日志：

```bash
# Enable GC verbose logging
adb shell setprop dalvik.vm.extra-opts "-verbose:gc"

# Force GC via DDMS or:
adb shell kill -10 <pid>  # SIGUSR1

# Observe GC log
adb logcat -s 'art:I' | grep -E "GC|gc"
```

GC 日志条目包括：

- 收集器类型（CC、CMC 等）
- GC 触发原因（Alloc、Background、Explicit 等）
- 暂停时间
- 释放的对象/字节数
- 堆利用率

### 练习 18.5 -- 分析应用并触发后台 dex 优化（bg-dexopt）

抓取 profile 并触发后台优化：

```bash
# Get the current profile for an app
adb shell dumpsys package <package> | grep -A5 "dexopt state"

# Force profile compilation
adb shell cmd package bg-dexopt-job <package>

# Check the compilation result
adb shell dumpsys package <package> | grep -A5 "dexopt state"
```

观察编译器过滤器（compiler filter）的变化，从 `verify` 或 `speed-profile` 变为更高的优化级别。

### 练习 18.6 -- 检查 odrefresh 行为

在模拟的 APEX 更新后检查 odrefresh 状态：

```bash
# Check current odrefresh status
adb shell cat /data/misc/apexdata/com.android.art/cache-info.xml

# Check which ISAs have boot images
adb shell ls /data/misc/apexdata/com.android.art/dalvik-cache/

# Force odrefresh to check artifacts
adb shell /apex/com.android.art/bin/odrefresh --check
```

### 练习 18.7 -- 检查原生库命名空间

查看 libnativeloader 如何为应用配置命名空间：

```bash
# List public libraries
adb shell cat /system/etc/public.libraries.txt

# Check vendor public libraries
adb shell cat /vendor/etc/public.libraries.txt 2>/dev/null

# See the linker namespace configuration for an app process
adb shell cat /proc/<pid>/maps | grep -i "linker_namespaces"
```

### 练习 18.8 -- 使用 JVMTI 进行调试

将 JVMTI 代理（agent）附加到正在运行的进程：

```bash
# Enable debuggable mode for an app
adb shell setprop wrap.<package> \
    'am start -D -n <package>/<activity>'

# List available JVMTI agents
ls /apex/com.android.art/lib64/
```

在 Android Studio 中，使用 "Attach Debugger" 功能并选择 "Java and Native" 调试类型，即可同时查看 Java 和原生栈帧。

### 练习 18.9 -- 遍历类加载链

编写一个简单的测试，演示类加载器委托：

```java
// In an Android test
ClassLoader cl = getClass().getClassLoader();
while (cl != null) {
    Log.d("ClassLoader", cl.getClass().getName());
    cl = cl.getParent();
}
// Expected output:
// dalvik.system.PathClassLoader
// java.lang.BootClassLoader
```

将其与 18.6.3 节中描述的 `FindClass` 委托模型进行对比。

### 练习 18.10 -- 测量 GC 暂停时间

收集正在运行的应用的 GC 指标：

```bash
# Dump ART runtime info
adb shell kill -3 <pid>  # SIGQUIT

# Read the trace file
adb shell cat /data/anr/traces.txt | head -100
```

查找 "Cumulative GC" 部分，显示：

- 总 GC 时间
- GC 周期数
- 平均和最大暂停时间
- 堆利用率
- 每个周期释放的字节数

### 练习 18.11 -- 手动构建并运行 dex2oat

手动调用 dex2oat 以了解其命令行接口：

```bash
# Run dex2oat with verbose output
/apex/com.android.art/bin/dex2oat \
    --dex-file=/path/to/app.apk \
    --oat-file=/tmp/app.oat \
    --compiler-filter=speed-profile \
    --profile-file=/path/to/primary.prof \
    --instruction-set=arm64 \
    --verbose-methods=* \
    2>&1 | head -100
```

将可用选项与 `art/dex2oat/dex2oat.cc` 中的代码进行对比。

### 练习 18.12 -- 跟踪 ART 启动过程

使用 Perfetto 跟踪 ART 的启动序列：

```bash
# Record a Perfetto trace with ART categories
perfetto -c - --txt <<EOF
buffers: { size_kb: 63488 }
data_sources: {
  config {
    name: "linux.ftrace"
    ftrace_config {
      ftrace_events: "ftrace/print"
      atrace_categories: "dalvik"
      atrace_categories: "art"
    }
  }
}
duration_ms: 10000
EOF
```

在 Perfetto UI 中，查找：

- `ClassLinker::InitFromBootImage` -- 启动镜像加载
- `VerifyClass` -- 类验证
- `Jit::CompileMethod` -- JIT 编译
- GC 暂停事件

### 练习 18.13 -- 检查 ArtMethod 内部结构

使用 `adb` 转储正在运行的进程的方法信息：

```bash
# Dump all methods of a specific class
adb shell cmd activity dump-heap <pid> /data/local/tmp/heap.hprof
# Then analyze with Android Studio's heap profiler

# Alternatively, use SIGQUIT to see method info in the trace
adb shell kill -3 <pid>
adb shell cat /data/anr/traces.txt | grep -A5 "ArtMethod"
```

### 练习 18.14 -- 比较编译器过滤器

使用不同的编译器过滤器编译同一个 APK，并比较结果：

```bash
# Verify only (fastest compile, slowest run)
dex2oat --compiler-filter=verify --dex-file=app.apk --oat-file=verify.oat

# Speed (compile everything)
dex2oat --compiler-filter=speed --dex-file=app.apk --oat-file=speed.oat

# Compare file sizes
ls -la verify.oat speed.oat

# Compare using oatdump
oatdump --oat-file=verify.oat --header-only
oatdump --oat-file=speed.oat --header-only
```

观察 OAT 文件大小和已编译方法数量的差异。

### 练习 18.15 -- 监控类加载

启用类加载详细日志并观察类加载器委托：

```bash
# Enable verbose class loading
adb shell setprop dalvik.vm.extra-opts "-verbose:class"

# Launch an app
adb shell am start -n com.example.app/.MainActivity

# Watch class loading in logcat
adb logcat -s 'art:V' | grep -E "Loading|Loaded|Linking|Verified"
```

你应该能看到每个类的过程：加载（Loading） -> 已加载（Loaded） -> 链接中（Linking） -> 已验证（Verified） -> 初始化中（Initializing） -> 已初始化（Initialized）。

### 练习 18.16 -- 检查启动镜像

检查启动镜像的内容：

```bash
# List boot image files
adb shell ls -la /system/framework/arm64/boot*.art
adb shell ls -la /system/framework/arm64/boot*.oat
adb shell ls -la /system/framework/arm64/boot*.vdex

# Dump boot image info
oatdump --image=/system/framework/arm64/boot.art --dump:art

# Count classes in the boot image
oatdump --image=/system/framework/arm64/boot.art --dump:art | \
    grep "class_def" | wc -l
```

### 练习 18.17 -- 配置文件引导优化工作流

模拟完整的 PGO（配置文件引导优化）工作流：

```bash
# Step 1: Install app (gets verify filter initially)
adb install app.apk

# Step 2: Use the app to generate profile data

# Step 3: Check profile exists
adb shell ls -la /data/misc/profiles/cur/0/com.example.app/

# Step 4: Merge profiles
adb shell cmd package compile -m speed-profile -f com.example.app

# Step 5: Verify the result
adb shell dumpsys package com.example.app | grep "compilation"
```

### 练习 18.18 -- 探索 GC 空间

转储正在运行的进程的堆空间布局：

```bash
# Trigger heap dump via SIGQUIT
adb shell kill -3 <pid>

# Look for space information in the trace
adb shell cat /data/anr/traces.txt | grep -A20 "Heap:"
```

你应该能看到：

-  RegionSpace 的大小和利用率
- LargeObjectSpace
- 不可移动空间（Non-moving space）
- 镜像空间（Image spaces，即 boot image）
- 总堆大小和空闲空间

### 练习 18.19 -- VDEX 文件分析

检查 VDEX 文件的内容：

```bash
# Find the VDEX file for an app
adb shell find /data/dalvik-cache -name "*.vdex" | head -5

# Use oatdump to examine the VDEX
oatdump --vdex-file=/path/to/file.vdex --dump:vdex-sections

# Check verifier dependencies
oatdump --vdex-file=/path/to/file.vdex --dump:verifier-deps
```

### 练习 18.20 -- 理解 ArtMethod 入口点

编写一个简单的应用，观察方法入口点如何变化：

```java
public class EntryPointDemo {
    // This method starts interpreted
    public static int compute(int n) {
        int sum = 0;
        for (int i = 0; i < n; i++) {
            sum += i;
        }
        return sum;
    }

    public static void main(String[] args) {
        // First call: interpreted via Nterp
        compute(10);

        // After many calls: JIT compiles it
        for (int i = 0; i < 100000; i++) {
            compute(100);
        }
        // Now compute() runs compiled code
    }
}
```

监控 JIT 编译：
```bash
adb shell setprop dalvik.vm.extra-opts "-verbose:jit"
adb logcat -s art | grep "compute"
```

你应该能看到方法从解释执行过渡到基线编译，再到优化编译。

### 练习 18.21 -- 检查监视器竞争

创建一个多线程应用，使其发生监视器竞争，并观察瘦锁向胖锁的膨胀过程：

```java
public class MonitorDemo {
    static final Object lock = new Object();
    static volatile int counter = 0;

    public static void main(String[] args) throws Exception {
        Thread[] threads = new Thread[10];
        for (int i = 0; i < 10; i++) {
            threads[i] = new Thread(() -> {
                for (int j = 0; j < 10000; j++) {
                    synchronized (lock) {
                        counter++;
                    }
                }
            });
        }
        for (Thread t : threads) t.start();
        for (Thread t : threads) t.join();
        System.out.println("Counter: " + counter);
    }
}
```

监视器竞争可以通过以下方式观察：
```bash
# Enable monitor logging
adb shell setprop dalvik.vm.extra-opts "-verbose:monitor"
adb logcat | grep "monitor"
```

### 练习 18.22 -- 端到端的配置文件引导编译

执行一个完整的配置文件引导编译周期：

```bash
# 1. Check initial compilation state
adb shell dumpsys package com.example.app | grep "status"

# 2. Clear existing profiles
adb shell cmd package clear-profiles com.example.app

# 3. Use the app normally for 5 minutes to generate profile data

# 4. Dump the profile
adb shell cmd package dump-profiles com.example.app

# 5. Trigger PGO compilation
adb shell cmd package compile -m speed-profile -f com.example.app

# 6. Verify the new compilation state
adb shell dumpsys package com.example.app | grep "status"

# 7. Compare cold-start time before and after PGO
adb shell am force-stop com.example.app
time adb shell am start -W com.example.app/.MainActivity
```

### 练习 18.23 -- 检查锁字

使用堆转储检查对象锁状态：

```bash
# Capture a heap dump
adb shell am dumpheap <pid> /data/local/tmp/heap.hprof
adb pull /data/local/tmp/heap.hprof

# Analyze with Android Studio's Memory Profiler or jhat
# Look for objects with non-zero lock word values
# indicating active monitors or hash codes
```

### 练习 18.24 -- 比较解释执行与编译执行的性能

创建一个微基准测试（micro-benchmark）并使用不同的编译设置运行：

```bash
# Run with interpreter only (no JIT, no AOT)
adb shell setprop dalvik.vm.usejit false
adb shell cmd package compile -m verify -f com.example.benchmark

# Run the benchmark and record time

# Run with JIT enabled
adb shell setprop dalvik.vm.usejit true
# Run the benchmark again and compare

# Run with full AOT
adb shell cmd package compile -m speed -f com.example.benchmark
# Run the benchmark again and compare all three
```

典型的加速比：

- 解释器：1x（基准）
- 基线 JIT：3-5x
- 优化 JIT/AOT：5-20x（取决于工作负载）

### 练习 18.25 -- 模拟 OTA 更新并观察 odrefresh

模拟 OTA 更新后发生的情况：

```bash
# Check current odrefresh cache info
adb shell cat /data/misc/apexdata/com.android.art/cache-info.xml

# Delete artifacts to simulate need for recompilation
adb shell rm -rf /data/misc/apexdata/com.android.art/dalvik-cache/

# Trigger odrefresh manually
adb shell /apex/com.android.art/bin/odrefresh --compile

# Check metrics
adb shell cat /data/misc/apexdata/com.android.art/cache-info.xml
```

---

---
## 总结

ART 运行时是一个多层执行引擎，在启动延迟、峰值吞吐量、内存效率和可调试性之间取得平衡。其关键架构决策包括：

1. **多层编译** —— 解释器（Interpreter）、基线 JIT（baseline JIT）、优化 JIT（optimized JIT）与 AOT 编译（Ahead-of-Time compilation）协同工作。基于配置文件引导的优化（Profile-guided optimization）弥合了冷启动性能与峰值吞吐之间的鸿沟。

2. **并发垃圾回收** —— CC 收集器（Concurrent Copying collector）通过读屏障（read barriers）并发拷贝对象，在典型工作负载下实现亚毫秒级停顿时间。更新的 CMC 收集器（Concurrent Mark Compact collector）通过原地压缩（in-place compaction）进一步降低内存开销。

3. **DEX 作为通用格式** —— DEX 文件格式（Dalvik Executable）提供了一种紧凑、去重、可内存映射的字节码表示。VDEX 文件（Verified DEX）缓存验证结果，OAT 文件（Ahead-of-Time）存储预编译的本地代码。

4. **模块化交付** —— 通过 Project Mainline（项目主线），ART 模块（APEX，Android Package）可以独立于系统其余部分进行更新。`odrefresh`（On-Device Refresh）确保更新后重新生成编译产物。

5. **命名空间隔离** —— `libnativeloader` 在应用、供应商和平台原生库之间执行严格边界，同时支持 Treble 兼容性和安全性。

6. **丰富的调试支持** —— 基于 JVMTI（JVM Tool Interface）实现全功能调试，包括断点、类重定义、堆检查和方法追踪——全部建立在稳固的运行时插桩基础之上。

7. **JNI 桥接** —— JNI 实现支持多种优化层级（@CriticalNative、@FastNative、标准 JNI），并通过 CheckJNI 提供全面的调试支持。间接引用表（Indirect reference tables）防止因 GC 导致的对象移动（GC-induced object movement）引发问题。

8. **设备端刷新** —— `odrefresh` 通过检测 APEX 版本变更、启动类路径（boot classpath）校验和以及系统属性，触发选择性重编译，确保编译产物在系统更新后依然有效。