# 第 7 章：Bionic 与动态链接器

Android 并不使用 GNU C 库（glibc），而是依赖 **Bionic**——一个从头为移动设备设计的自定义 C 库。本章将从源码层面深度剖析 Bionic 的架构、其系统调用接口、加载所有 Android 原生二进制文件的动态链接器（dynamic linker），以及 VNDK 命名空间隔离机制——该机制在库加载层面强制实施了 Treble 架构边界。

Android 上的每一个原生进程——从引导系统的 init 守护进程到你刚刚启动的应用——都会经过这里所分析的代码。相关源文件位于 AOSP 源码树的 `bionic/` 目录下，配套基础设施位于 `system/linkerconfig/` 和 `build/soong/cc/`。
## 7.1 Bionic：Android 的 C 库

### 7.1.1 为什么不采用 glibc？

选择创建新的 C 库而非直接使用 glibc，是 Android 历史上最早也影响最为深远的决策之一。原因涉及法律和技术两个层面：

1. **许可协议。** glibc 以 LGPL 协议授权。尽管 LGPL 允许动态链接而不要求调用方同样以 Copyleft 协议开源，但 Android 团队希望彻底消除设备厂商和应用开发者的任何法律歧义。Bionic 采用三条款 BSD 协议授权，对下游使用几乎没有任何额外限制。

2. **体积。** glibc 为通用 Linux 系统设计，支持数十种区域设置（locales）、庞大的国际化机制、NSS（名称服务切换）模块以及丰富的 GNU 扩展。对于闪存和内存都受限的移动设备而言，这种开销是不希望看到的。Bionic 去掉了 Android 不需要的一切。

3. **启动速度。** 每个 Android 应用都从 Zygote 进程 fork 而来，并且很多原生守护进程都在启动阶段启动。动态链接和 C 库初始化的时间要乘以成百上千个进程。Bionic 为快速启动而设计：动态链接器（dynamic linker）十分精简，初始化路径很短，且线程局部存储（TLS）的布局在编译时确定而非运行时计算得到。

4. **Android 特有的功能。** Bionic 直接与 Android 的属性系统、日志基础设施（liblog）、安全模型（在 Zygote fork 阶段施加的 seccomp-BPF 过滤器）以及内存分配器（Scudo）集成。若要在 glibc 上实现这些集成则需要大量补丁。

5. **线程模型。** Bionic 的 pthread 实现与 Linux 内核的线程原语（clone、futex、robust mutexes）紧密耦合，并去掉了 Android 不使用的 POSIX 线程取消等功能。

### 7.1.2 源码树组织

Bionic C 库源码位于：

```
bionic/libc/
```

该目录包含 39 个顶级条目（其中 26 个为目录）。最重要的几个如下：

| 目录 | 用途 |
|-----------|---------|
| `bionic/` | 核心 C 库实现（约 240 个 .cpp 文件） |
| `arch-arm/` | ARM 32 位汇编及架构相关代码 |
| `arch-arm64/` | AArch64 汇编、IFUNC 解析器、Oryon 优化 |
| `arch-x86/` | x86 32 位代码 |
| `arch-x86_64/` | x86-64 代码 |
| `arch-riscv64/` | RISC-V 64 位代码 |
| `arch-common/` | 架构无关的汇编辅助代码 |
| `include/` | 面向 NDK 暴露的公共 C 库头文件 |
| `kernel/` | 经过清洗的 Linux 内核头文件 |
| `private/` | libc 与 linker 之间共享的内部头文件 |
| `seccomp/` | Seccomp-BPF 策略生成与安装 |
| `stdio/` | 标准 I/O 实现 |
| `dns/` | DNS 解析器（精简自 NetBSD 的解析器） |
| `upstream-freebsd/` | 从 FreeBSD 导入的代码 |
| `upstream-netbsd/` | 从 NetBSD 导入的代码 |
| `upstream-openbsd/` | 从 OpenBSD 导入的代码 |
| `async_safe/` | 异步信号安全的日志与格式化 |
| `system_properties/` | Android 属性系统客户端 |
| `tools/` | 代码生成脚本（gensyscalls.py、genseccomp.py） |
| `tzcode/` | 时区处理（来自 IANA tz 数据库） |
| `platform/` | 平台相关头文件 |
| `memory/` | 分配器插桩：`malloc_debug/`、`malloc_hooks/`、`replay/`、`trace_analysis/` |
| `portable-simd/` | 跨架构的可移植 SIMD 字符串例程（见第 7.1.7 节） |

`bionic/libc/portable-simd/` 目录是最近新增的内容：它包含一组 SIMD 字符串函数（`strlen`、`memchr`、`strspn`、`strcspn`），这些函数写成基于 `VectorTraits` 接口的模板，并按照每种向量类型（SSE、AVX2 等）进行实例化。第七章第七节将详细介绍。

### 7.1.3 核心库：bionic/libc/bionic/

`bionic/libc/bionic/` 目录是 C 库的核心，包含大约 240 个源文件，实现了从 `malloc()` 到 `pthread_create()` 的所有内容。关键文件包括：

**进程初始化：**

- `libc_init_common.cpp` —— 静态和动态可执行文件的公共初始化逻辑
- `libc_init_dynamic.cpp` —— 动态链接可执行文件的初始化路径
- `libc_init_static.cpp` —— 静态链接可执行文件的初始化路径

**线程：**

- `pthread_create.cpp` —— 线程创建
- `pthread_mutex.cpp` —— 互斥锁实现（使用 Linux futex）
- `pthread_cond.cpp` —— 条件变量
- `pthread_rwlock.cpp` —— 读写锁
- `pthread_internal.h` —— 内部线程状态结构体

**内存分配：**

- `malloc_common.cpp` —— 分配器的分发层

摘自 `bionic/libc/bionic/malloc_common.cpp`（第 67–77 行）：

```cpp
extern "C" void* calloc(size_t n_elements, size_t elem_size) {
  auto dispatch_table = GetDispatchTable();
  if (__predict_false(dispatch_table != nullptr)) {
    return MaybeTagPointer(dispatch_table->calloc(n_elements, elem_size));
  }
  void* result = Malloc(calloc)(n_elements, elem_size);
  if (__predict_false(result == nullptr)) {
    warning_log("calloc(%zu, %zu) failed: returning null pointer", n_elements, elem_size);
  }
  return MaybeTagPointer(result);
}
```

这种分发模式是 Bionic 内存分配架构的基础。`GetDispatchTable()` 调用会检查是否安装了调试（debug）或性能剖析（profiling）版本的 malloc。如果已安装，调用会被重定向。否则，会通过 `Malloc()` 宏回退到 Scudo（默认分配器）。`MaybeTagPointer()` 调用在支持内存标记扩展（MTE）的硬件上实现指针标记。

每个分配器入口点都经过相同的模式。`reallocarray`（以前只是一个薄封装）现在已成为分发表（dispatch table）的完整成员，与 `malloc`、`calloc`、`realloc`、`memalign` 等一样，以便调试器和钩子分配器可以拦截其带溢出检查的乘法计算。摘自 `bionic/libc/bionic/malloc_common.cpp`（第 220–227 行）：

```cpp
extern "C" void* reallocarray(void* old_mem, size_t item_count, size_t item_size) {
  auto dispatch_table = GetDispatchTable();
  old_mem = MaybeUntagAndCheckPointer(old_mem);
  if (__predict_false(dispatch_table != nullptr)) {
    return MaybeTagPointer(dispatch_table->reallocarray(old_mem, item_count, item_size));
  }
  return MaybeTagPointer(Malloc(reallocarray)(old_mem, item_count, item_size));
}
```

同样的 `dispatch_table` 间接层也为 `bionic/libc/include/malloc.h` 中声明的 `mallopt()` 调优选项提供支持，包括内存压力响应器使用的 purge 系列：`M_PURGE`（将空闲内存返还给内核，API 31）、`M_PURGE_ALL`（返还所有内存，API 34）以及 `M_PURGE_FAST`（一种快速、非阻塞的部分清理，旨在经常调用，于 API 37（Android 17）中引入）。

**系统调用包装函数：**

- `clone.cpp`、`exec.cpp`、`fork.cpp` —— 进程管理
- `socket.cpp`、`accept.cpp` —— 网络 I/O

**字符串和内存操作：**

- 通过 IFUNC（间接函数）分发实现架构优化

**动态库支持：**

- `dl_iterate_phdr_static.cpp` —— 静态可执行文件的 `dl_iterate_phdr`
- `dlfcn.cpp` —— `dlopen`/`dlsym`/`dlclose` 包装函数

### 7.1.4 进程初始化

当动态链接的可执行文件启动时，内核会映射可执行文件和动态链接器（见第 7.3 节）。链接器执行重定位，然后调用 libc 的 `.preinit_array` 入口 `__libc_preinit`。该函数定义在 `bionic/libc/bionic/libc_init_dynamic.cpp` 中，会在其他任何共享库初始化之前运行：

摘自 `bionic/libc/bionic/libc_init_dynamic.cpp`（第 29–42 行）：

```cpp
/*
 * This source files provides two important functions for dynamic
 * executables:
 *
 * - a C runtime initializer (__libc_preinit), which is called by
 *   the dynamic linker when libc.so is loaded. This happens before
 *   any other initializer (e.g. static C++ constructors in other
 *   shared libraries the program depends on).
 *
 * - a program launch function (__libc_init), which is called after
 *   all dynamic linking has been performed.
 */
```

初始化序列如下：

```mermaid
sequenceDiagram
    participant Kernel
    participant Linker as Dynamic Linker
    participant LibC as libc.so
    participant App as Application

    Kernel->>Linker: Map ELF, transfer control
    Linker->>Linker: Self-relocate
    Linker->>Linker: Load dependencies (BFS)
    Linker->>Linker: Relocate all libraries
    Linker->>LibC: Call __libc_preinit()
    LibC->>LibC: Init TLS, stack guard, properties
    Linker->>Linker: Call .init_array for all libs
    Linker->>App: Jump to entry point
    App->>LibC: __libc_init()
    LibC->>App: Call main()
```

`__libc_preinit_impl` 函数执行以下关键步骤：

1. **TLS 代次同步** —— 将 libc 的 TLS 代次计数器注册到链接器中，使 TLS 模块保持同步。
2. **全局变量初始化** —— 设置 `__libc_globals`，这是一个写保护的结构体，包含分配器分发表。
3. **公共初始化** —— 调用 `__libc_init_common()` 来初始化系统属性客户端、设置 `environ` 指针并配置堆分配器。
4. **Netd 客户端初始化** —— 注册 DNS 解析钩子。
5. **回调注册** —— 为链接器提供 HWASan 库加载/卸载事件和 MTE 栈重映射的回调。

摘自 `bionic/libc/bionic/libc_init_common.cpp`（第 58–61 行）：

```cpp
__LIBC_HIDDEN__ constinit WriteProtected<libc_globals> __libc_globals;
__LIBC_HIDDEN__ constinit _Atomic(bool) __libc_memtag_stack;
__LIBC_HIDDEN__ constinit bool __libc_memtag_stack_abi;
```

`WriteProtected<>` 模板将全局变量结构体映射到通常只读的内存页中。修改时需要显式获取 `ProtectedDataGuard`，它会暂时将页面重新映射为可写。这可以防止分配器分发表等关键数据被破坏。

### 7.1.5 线程局部存储与 Bionic 线程控制块

Bionic 的 TLS 实现与内核紧密集成。每个线程都有一个**线程控制块（Thread Control Block，TCB）**，可通过专用寄存器（AArch64 上为 TPIDR_EL0，x86-64 上为 FS 段寄存器）访问。TCB 布局定义在 `bionic/libc/private/bionic_tls.h` 中。

摘自 `bionic/libc/bionic/pthread_create.cpp`（第 62–71 行）：

```cpp
__attribute__((no_stack_protector))
void __init_tcb_stack_guard(bionic_tcb* tcb) {
  // GCC looks in the TLS for the stack guard on x86, so copy it there
  // from our global.
  tcb->tls_slot(TLS_SLOT_STACK_GUARD) = reinterpret_cast<void*>(__stack_chk_guard);
}

void __init_bionic_tls_ptrs(bionic_tcb* tcb, bionic_tls* tls) {
  tcb->thread()->bionic_tcb = tcb;
  tcb->thread()->bionic_tls = tls;
  tcb->tls_slot(TLS_SLOT_BIONIC_TLS) = tls;
}
```

关键 TLS 槽位包括：

| 槽位 | 用途 |
|------|---------|
| `TLS_SLOT_SELF` | 指向 TCB 自身的指针 |
| `TLS_SLOT_THREAD_ID` | 用于快速 `gettid()` 的线程 ID |
| `TLS_SLOT_STACK_GUARD` | 用于 `-fstack-protector` 的栈金丝雀（Stack Canary） |
| `TLS_SLOT_BIONIC_TLS` | 指向完整的 `bionic_tls` 结构体的指针 |
| `TLS_SLOT_DTV` | 用于 ELF TLS 的动态线程向量 |
| `TLS_SLOT_ART` | 为 Android 运行时保留 |

这种固定布局意味着访问线程局部状态无需函数调用或哈希表查询，只需读取寄存器并加上常量偏移。特别是在启用了栈保护（stack-protected）的代码中，每次函数进入和退出都需要访问栈金丝雀，因此将其放在固定的 TLS 槽位对性能至关重要。

### 7.1.6 架构特定优化

Bionic 为性能关键的函数提供了架构特定的实现，其中最值得注意的是字符串和内存操作。

**IFUNC 分发：**

在 AArch64 上，类似 `memcpy`、`memset`、`strcmp` 和 `strlen` 这样的函数在程序启动时通过 GNU IFUNC 解析器进行分发。解析器会检查 CPU 特性并选择最优实现。

摘自 `bionic/libc/arch-arm64/ifuncs.cpp`（第 37–50 行、第 70–82 行）：

```cpp
inline int implementer(uint64_t midr_el1) { return (midr_el1 >> 24) & 0xff; }
inline int variant(uint64_t midr_el1) { return (midr_el1 >> 20) & 0xf; }
inline int part(uint64_t midr_el1) { return (midr_el1 >> 4) & 0xfff; }
inline int revision(uint64_t midr_el1) { return (midr_el1 >> 0) & 0xf; }

static inline bool __bionic_is_oryon(unsigned long hwcap) {
  if (!(hwcap & HWCAP_CPUID)) return false;
  unsigned long midr;
  __asm__ __volatile__("mrs %0, MIDR_EL1" : "=r"(midr));
  return implementer(midr) == 'Q' && part(midr) <= 15;
}

// ...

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

这段代码展示了 AArch64 上的四种 `memcpy` 实现：

1. **MOPS（内存操作指令）** —— 使用 Armv8.8-A CPYFE 指令实现硬件加速内存复制。在支持的芯片上，这是最快的执行路径。
2. **Oryon 非临时存储** —— Qualcomm Oryon 核心（实现者 'Q'，部分 0–15）在大数据量复制时受益于非临时存储，从而绕过缓存层次。实现位于 `bionic/libc/arch-arm64/oryon/memcpy-nt.S`。
3. **ASIMD（NEON）** —— 使用 128 位 SIMD 加载/存储对。这是大多数 AArch64 设备的标准快速路径。
4. **通用回退** —— 为缺少 ASIMD 的核心提供的标量回退实现（在 AArch64 上仅具理论意义，但保留以保完备性）。

同样，`memchr` 具有 MTE 感知和标准两种变体：

```cpp
DEFINE_IFUNC_FOR(memchr) {
  if (arg->_hwcap2 & HWCAP2_MTE) {
    RETURN_FUNC(memchr_func_t, __memchr_aarch64_mte);
  } else {
    RETURN_FUNC(memchr_func_t, __memchr_aarch64);
  }
}
```

MTE 感知的变体必须处理搜索缓冲区中指针标签不匹配的情况，这要求进行标签剥离后的比较。该文件中多项解析器（用于 `memcpy`、`strlen`、`strcmp` 等）都带有明确的 `// TODO: enable the SVE version.` 注释：SVE 优化的例程已在上游实现，但在相关的 HWCAP 检测机制完成连接之前暂不启用，因此在当前硅片上的分发会回退到 MOPS、Oryon 或 ASIMD 路径。

这些解析器所选择的手工调优 AArch64 实现并非在 Bionic 内部维护。它们来自 Arm 的 `arm-optimized-routines` 项目，检出至 `external/arm-optimized-routines/`，并以静态库 `libarm-optimized-routines-string` 和 `libarm-optimized-routines-mem` 的形式链入 libc（见 `bionic/libc/Android.bp`）。通过刷新此导入，Bionic 无需手工重写汇编即可获得新的微架构优化。

**架构特定的汇编文件：**

每个架构目录都为最关键的路径提供了手工编写的汇编代码：

| 架构 | 关键汇编文件 |
|-------------|-------------------|
| `arch-arm64/bionic/` | `syscall.S`、`setjmp.S`、`vfork.S`、`__bionic_clone.S` |
| `arch-arm64/string/` | `__memcpy_chk.S`、`__memset_chk.S` |
| `arch-arm64/oryon/` | `memcpy-nt.S`、`memset-nt.S` |
| `arch-arm/bionic/` | Cortex-A53/A55/A7/A9/A15/Krait/Kryo 特定的例程 |
| `arch-x86_64/bionic/` | `syscall.S`、`setjmp.S` |
| `arch-x86_64/string/` | SSE/AVX 优化的字符串操作 |
| `arch-riscv64/bionic/` | `syscall.S`、`setjmp.S` |
| `arch-riscv64/string/` | RISC-V 字符串操作 |

ARM 32 位的代码树尤其丰富，拥有针对 Cortex-A53、Cortex-A55、Cortex-A7、Cortex-A9、Cortex-A15、Krait（Qualcomm）和 Kryo（Qualcomm）的 CPU 特定子目录。ARM 上的 IFUNC 解析器根据 `/proc/cpuinfo` 或 HWCAP 值在运行时从这些实现中选择。

### 7.1.7 上游代码与 BSD 传统

Bionic 并非所有代码都从头实现，它从三种 BSD 操作系统中导入了代码：

- **OpenBSD**：提供了 `strlcpy`、`strlcat`、`arc4random`、`reallocarray` 以及标准字符串库的很大一部分。OpenBSD 对安全性的注重使其成为加固版实现的天然来源。
- **FreeBSD**：贡献了数学库（`libm`）的部分代码、区域设置支持及一些字符串函数。
- **NetBSD**：提供了 DNS 解析器（`bionic/libc/dns/`）和一些杂项工具函数。

导入的代码保存在单独的目录（`upstream-openbsd/`、`upstream-freebsd/`、`upstream-netbsd/`）中，并定期更新以纳入上游的错误修复和安全补丁。在 x86-64 上，部分字符串函数已切换至 FreeBSD 的优化实现（`memchr`、`memrchr`、`strrchr`、`strchrnul`、`memccpy`），而 `strtok`/`strtok_r`/`strpbrk`/`strsep` 则基于 Bionic 自有的 `strcspn`/`strspn`（`bionic/libc/bionic/string.cpp`）进行了重写。

**可移植 SIMD 实验：**

手工编写针对特定架构的汇编代码性能极佳，但维护成本高昂。为了用较少精力获得大部分加速效果，Bionic 新增了 `bionic/libc/portable-simd/` 目录，其中存放着用 C++ 模板编写的字符串例程，这些模板基于 `VectorTraits` 接口，并按不同的向量类型进行实例化。模板编译时依赖于 Google 的 Highway SIMD 库（`external/google-highway`），该库仅以头文件形式引入：

摘自 `bionic/libc/portable-simd/portable_simd_detail.h`（第 88–92 行）：

```cpp
#include <hwy/highway.h>

// Convenience shortcut for "the highway namespace that's been selected through
// the dynamic dispatch mechanism".
namespace hn = hwy::HWY_NAMESPACE;
```

单个 `strlen.cpp` 会为每个目标（SSE、AVX2 等）构建一次，而 Highway 在运行时会选择合适的向量宽度。函数通过 `portable_simd_exports.h` 导出给 libc 的其他部分；`strlen`、`memchr`、`strspn` 和 `strcspn` 是首批迁移的函数。该目录的 `README.md` 明确表示其目标是“以很少的成本获得手工精心编写汇编 80%+ 的效能提升”，而并非要超越最好的手工优化例程。

### 7.1.8 属性系统客户端

Android 的系统属性（`__system_property_get`、`__system_property_set`）部分在 Bionic 中实现。`bionic/libc/system_properties/` 中的客户端代码通过映射到每个进程的共享内存区域提供无锁读取。这就是 Android 上每个进程无需 IPC 开销即可读取系统属性的方式。

属性区域在 `__libc_init_common()` 过程中初始化：

摘自 `bionic/libc/bionic/libc_init_common.cpp`（第 54 行）：

```cpp
extern "C" int __system_properties_init(void);
```

该函数映射属性区文件（`/dev/__properties__/`）并设置属性读取所需的内部数据结构。

### 7.1.9 Bionic 与 glibc 特性对比

| 特性 | Bionic | glibc |
|---------|--------|-------|
| 许可协议 | BSD | LGPL |
| 尺寸（剥离后） | ~1 MB | ~8 MB |
| 区域设置支持 | 最小化（ASCII + UTF-8） | 完整的 ICU 级别 |
| NSS 模块 | 不支持 | 支持 |
| 线程取消 | 不支持 | 支持 |
| 栈保护 | 固定的 TLS 槽位 | 可变偏移量 |
| 默认分配器 | Scudo | ptmalloc2 |
| 从 APK 加载动态库 | 支持（支持 ZIP 文件） | 不支持 |
| `android_dlopen_ext` | 支持 | 不适用 |
| seccomp 集成 | 内置 | 外部 |
| 属性系统 | 内置 | 不适用 |
| FORTIFY_SOURCE | 增强版 | 标准版 |

### 7.1.10 内存安全特性

Bionic 包含多项 glibc 不具备的内存安全特性：

**MTE（内存标记扩展）：**
在 Armv8.5-A 及以后的硬件上，Bionic 支持堆内存和栈内存的 MTE。`arch-arm64/bionic/` 中的 `note_memtag_heap_async.S` 和 `note_memtag_heap_sync.S` 文件包含请求为堆分配启用 MTE 的 ELF 注释。

**Scudo 加固分配器：**
Bionic 的默认分配器是 Scudo，这是一种经过安全加固的分配器，提供保护页、隔离区和完整性检查。`malloc_common.cpp` 中的分发机制使 Scudo 能够被透明地替换为调试分配器。

**GWP-ASan：**
一种采样分配器，集成于 `gwp_asan_wrappers.h` 中，可在生产环境中捕获释放后使用（use-after-free）和缓冲区溢出错误。

**FORTIFY_SOURCE：**
Bionic 的 FORTIFY 实现比 glibc 更激进，在编译时和运行时对字符串和内存函数中的缓冲区溢出进行额外的检查。

**带标签指针：**
即使没有 MTE 硬件，Bionic 也能标记堆指针的高位字节（ARM 上的 Top-Byte Ignore/TBI），以检测特定类的内存损坏。

```mermaid
graph TD
    A[malloc call] --> B{Dispatch Table?}
    B -->|Debug malloc| C[Debug Allocator]
    B -->|Normal| D[Scudo Allocator]
    D --> E{GWP-ASan Sample?}
    E -->|Yes| F[GWP-ASan Guard Page Allocation]
    E -->|No| G[Scudo Normal Allocation]
    G --> H{MTE Enabled?}
    H -->|Yes| I[Tag Memory with Random Tag]
    H -->|No| J{TBI Tagging?}
    J -->|Yes| K[Tag Top Byte of Pointer]
    J -->|No| L[Return Raw Pointer]
    I --> L
    K --> L
    F --> L
    C --> L
```

---
## 7.2 系统调用接口（System Call Interface）

### 7.2.1 Android 系统调用的工作方式

用户空间代码与 Linux 内核之间的每一次交互都必须经过系统调用。Bionic 提供了此接口的用户空间部分：负责从用户态切换到内核态的薄汇编存根（stub），以及提供 POSIX API 的 C 包装函数。

系统调用接口分为三层：

```mermaid
graph TD
    A["Application Code<br/>(e.g., open(), read())"] --> B["Bionic C Wrapper<br/>(bionic/libc/bionic/*.cpp)"]
    B --> C["Assembly Stub<br/>(generated from SYSCALLS.TXT)"]
    C --> D["Kernel Entry<br/>(SVC #0 on ARM64)"]
    D --> E["Linux Kernel<br/>System Call Handler"]

    style A fill:#e1f5fe
    style B fill:#f3e5f5
    style C fill:#fff3e0
    style D fill:#fce4ec
    style E fill:#e8f5e9
```

### 7.2.2 SYSCALLS.TXT：系统调用定义文件

Bionic 中的所有系统调用存根都是从一个统一的定义文件自动生成的：

**源文件**：`bionic/libc/SYSCALLS.TXT`（391 行）

来自 `bionic/libc/SYSCALLS.TXT`（第 1-14 行）：

```
# This file is used to automatically generate bionic's system call stubs.
#
# It is processed by a python script named gensyscalls.py,
# normally run via the genrules in libc/Android.bp.
#
# Each non-blank, non-comment line has the following format:
#
#     func_name[|alias_list][:syscall_name[:socketcall_id]]([parameter_list]) arch_list
#
# where:
#     arch_list ::= "all" | arches
#     arches    ::= arch |  arch "," arches
#     arch      ::= "arm" | "arm64" | "riscv64" | "x86" | "x86_64" | "lp32" | "lp64"
```

SYSCALLS.TXT 中的每一行都描述了一个系统调用，包括其函数名、可选的别名、参数类型以及应为其生成存根的架构。其格式支持若干重要模式：

**直接系统调用映射：**
```
read(int, void*, size_t)        all
write(int, const void*, size_t) all
```

**重命名的系统调用（C 函数名与内核名不同）：**
```
__close:close(int)  all
__getpid:getpid()  all
__openat:openat(int, const char*, int, mode_t) all
```

`__close:close` 语法表示“生成一个名为 `__close` 的函数，该函数调用内核的 `close` 系统调用”。应用程序实际调用的 `close()` 函数是 `bionic/libc/bionic/` 中的一个 C 包装器，在调用 `__close` 之前会执行额外工作（如 FORTIFY 检查或 fdsan 校验）。

**按架构条件生成的系统调用：**
```
getuid:getuid32()   lp32
getuid()            lp64
```

在 32 位平台（`lp32`）上，`getuid` 函数调用内核的 `getuid32` 系统调用（因为原始的 `getuid` 使用 16 位 UID）。在 64 位平台（`lp64`）上，则直接调用 `getuid`。

**函数别名：**
```
lseek|lseek64(int, off_t, int) lp64
_exit|_Exit:exit_group(int)    all
```

竖线符号会创建多个共享同一实现的符号别名。在 64 位系统上，`lseek` 和 `lseek64` 完全相同，因为 `off_t` 是 64 位的。

**x86 socketcall 复用：**
```
__socket:socketcall:1(int, int, int) x86
__connect:socketcall:3(int, struct sockaddr*, socklen_t) x86
```

在 32 位 x86 上，Socket 操作通过一个独立的 `socketcall` 系统调用加上数字子命令进行复用。Bionic 的生成器会自动处理这一点。

### 7.2.3 系统调用存根生成

`gensyscalls.py` 脚本（`bionic/libc/tools/gensyscalls.py`）读取 SYSCALLS.TXT 并生成特定于架构的汇编存根。支持的架构有：

```python
SupportedArchitectures = [ "arm", "arm64", "riscv64", "x86", "x86_64" ]
```

**ARM 32 位存根（寄存器参数数量 ≤ 4）：**

```asm
ENTRY(%(func)s)
    mov     ip, r7
    .cfi_register r7, ip
    ldr     r7, =%(NR_name)s
    swi     #0
    mov     r7, ip
    .cfi_restore r7
    cmn     r0, #(MAX_ERRNO + 1)
    bxls    lr
    neg     r0, r0
    b       __set_errno_internal
END(%(func)s)
```

在 ARM 上，系统调用号放入寄存器 r7，SWI（软件中断）指令陷入内核。存根会保存和恢复 r7（Thumb 模式下的帧指针），以避免破坏调用栈。

**AArch64 syscall 函数：**

来自 `bionic/libc/arch-arm64/bionic/syscall.S`（第 31-49 行）：

```asm
ENTRY(syscall)
    /* Move syscall No. from x0 to x8 */
    mov     x8, x0
    /* Move syscall parameters from x1 thru x6 to x0 thru x5 */
    mov     x0, x1
    mov     x1, x2
    mov     x2, x3
    mov     x3, x4
    mov     x4, x5
    mov     x5, x6
    svc     #0

    /* check if syscall returned successfully */
    cmn     x0, #(MAX_ERRNO + 1)
    cneg    x0, x0, hi
    b.hi    __set_errno_internal

    ret
END(syscall)
```

这是 AArch64 的通用 `syscall()` 函数。系统调用号放入 x8，最多六个参数放入 x0 至 x5。`SVC #0` 指令进入内核。返回时，如果 x0 的值在 [-MAX_ERRNO, -1] 范围内，该错误会被取反并通过 `__set_errno_internal` 存入 `errno`。

### 7.2.4 系统调用目录

SYSCALLS.TXT 按类别定义了系统调用。以下是主要分组的分解：

**进程与身份管理：**
```
getuid(), getgid(), geteuid(), getegid()
setuid(), setgid(), setresuid(), setresgid()
getpid(), getppid(), getpgid(), getsid()
kill(), tgkill()
execve(), clone(), _exit()
```

**文件描述符：**
```
read(), write(), pread64(), pwrite64()
__close:close(), __openat:openat()
__fcntl64:fcntl64() (lp32), __fcntl:fcntl() (lp64)
__dup:dup(), __dup3:dup3()
```

**内存管理：**
```
__mmap2:mmap2() (lp32), mmap|mmap64() (lp64)
munmap(), mprotect(), madvise(), mremap()
__brk:brk(), mseal() (lp64 only)
```

**文件系统：**
```
chdir(), mount(), umount2(), getcwd()
fstatat64(), statx()
setxattr(), getxattr(), listxattr()
```

**网络（按架构）：**
```
__socket:socket()              arm,lp64
__socket:socketcall:1()        x86
bind(), listen(), __accept4:accept4()
```

**信号：**
```
__rt_sigaction:rt_sigaction()
__rt_sigprocmask:rt_sigprocmask()
__rt_sigsuspend:rt_sigsuspend()
__signalfd4:signalfd4()
```

**架构特定：**
```
__set_tls:__ARM_NR_set_tls(void*)                    arm
cacheflush:__ARM_NR_cacheflush(long, long, long)     arm
__riscv_flush_icache:riscv_flush_icache(void*, void*, unsigned long) riscv64
__set_thread_area:set_thread_area(void*)              x86
arch_prctl(int, unsigned long)                        x86_64
```

**VDSO 加速调用：**
```
__clock_getres:clock_getres(clockid_t, struct timespec*) all
__clock_gettime:clock_gettime(clockid_t, struct timespec*) all
__gettimeofday:gettimeofday(struct timeval*, struct timezone*) all
```

这三个系统调用通常由 VDSO（虚拟动态共享对象）处理，内核会将其映射到每个进程。VDSO 包含这些调用的用户空间实现，它们从内核管理的共享内存页中读取数据，避免了完整内核切换的开销。Bionic 的动态链接器会显式加载 VDSO（参见第 7.3 节）。

### 7.2.5 LP32 与 LP64 的差异

系统调用接口在 32 位和 64 位平台之间存在显著差异：

```mermaid
graph LR
    subgraph "LP32 (32-bit)"
        A1["off_t = 32 bits<br/>uid_t = 16 bits (historical)"]
        A2["getuid:getuid32()"]
        A3["lseek() + __llseek()"]
        A4["__mmap2:mmap2()"]
        A5["fstat64()"]
        A6["prlimit64()"]
        A7["*_time64() variants"]
    end

    subgraph "LP64 (64-bit)"
        B1["off_t = 64 bits<br/>uid_t = 32 bits"]
        B2["getuid()"]
        B3["lseek|lseek64()"]
        B4["mmap|mmap64()"]
        B5["fstat64|fstat()"]
        B6["prlimit64|prlimit()"]
        B7["Standard time calls"]
    end

    style A1 fill:#fff3e0
    style B1 fill:#e1f5fe
```

在 32 位系统上，许多系统调用带有 `64` 后缀，或使用寄存器对来传递 64 位参数。SYSCALLS.TXT 生成器会自动处理 ABI 要求，包括 ARM 的约束——64 位参数对必须从偶数号寄存器开始。

time64 变体（`SECCOMP_ALLOWLIST_COMMON.TXT` 第 76-91 行）尤其值得注意：

```
clock_gettime64(clockid_t, timespec64*) lp32
clock_settime64(clockid_t, const timespec64*) lp32
futex_time64(int*, int, int, const timespec64*, int*, int) lp32
```

这些是为应对 Y2038 问题而添加的：32 位 `time_t` 将在 2038 年 1 月溢出。

> `*_time64` 系统调用即使在 32 位平台上也会使用 64 位时间结构。

### 7.2.6 Seccomp-BPF：系统调用过滤

Android 使用 seccomp-BPF（带伯克利包过滤器（Berkeley Packet Filter）的安全计算）来限制应用程序进程可用的系统调用。这是一道关键的安全边界：即使攻击者在应用进程中实现了任意代码执行，也无法调用被 seccomp 过滤器阻止的危险系统调用。

Seccomp 策略由多个文本文件构建而成：

| 文件 | 用途 |
|------|---------|
| `SYSCALLS.TXT` | Bionic 所需的基础系统调用集合 |
| `SECCOMP_ALLOWLIST_COMMON.TXT` | 额外允许的调用（所有进程） |
| `SECCOMP_ALLOWLIST_APP.TXT` | 额外允许的调用（仅应用进程） |
| `SECCOMP_ALLOWLIST_SYSTEM.TXT` | 额外允许的调用（仅系统服务器） |
| `SECCOMP_BLOCKLIST_APP.TXT` | 从应用中移除的调用，即使在 SYSCALLS.TXT 中 |
| `SECCOMP_BLOCKLIST_COMMON.TXT` | 从所有 Zygote 子进程中移除的调用 |
| `SECCOMP_PRIORITY.TXT` | 优先检查的系统调用（热路径优化） |

**最终策略的计算公式：**

```
Final Allowlist = SYSCALLS.TXT - BLOCKLIST + ALLOWLIST
```

来自 `bionic/libc/SECCOMP_BLOCKLIST_APP.TXT`（第 1-7 行）：

```
# The final seccomp allowlist is SYSCALLS.TXT - SECCOMP_BLOCKLIST.TXT
#   + SECCOMP_ALLOWLIST.TXT
# Any entry in the blocklist must be in the syscalls file and not be in
#   the allowlist file
```

**应用被阻止的系统调用：**

`SECCOMP_BLOCKLIST_APP.TXT` 文件（50 行）从应用进程中移除了危险系统调用：

```
# Syscalls to modify IDs.
setgid32(gid_t)     lp32
setgid(gid_t)       lp64
setuid32(uid_t)     lp32
setuid(uid_t)       lp64

# Syscalls to modify times.
adjtimex(struct timex*)   all
clock_adjtime(clockid_t, struct timex*)   all
clock_settime(clockid_t, const struct timespec*)  all
settimeofday(const struct timeval*, const struct timezone*)   all

# Dangerous operations
chroot(const char*)  all
init_module(void*, unsigned long, const char*)  all
delete_module(const char*, unsigned int)   all
mount(const char*, const char*, const char*, unsigned long, const void*)  all
reboot(int, int, int, void*)  all
```

这些系统调用存在于 SYSCALLS.TXT 中（因为系统守护进程需要它们），但对未提权的应用进程来说过于危险。

**通用阻止列表**（`SECCOMP_BLOCKLIST_COMMON.TXT` 添加）：

```
swapon(const char*, int) all
swapoff(const char*) all
```

**应用允许列表**（`SECCOMP_ALLOWLIST_APP.TXT`，61 行）重新启用了应用需要但不在基础 SYSCALLS.TXT 集合中的特定调用，通常是为了向后兼容：

```
# Needed for debugging 32-bit Chrome
pipe(int pipefd[2])  lp32

# b/34813887
open(const char *path, int oflag, ... ) lp32,x86_64

# Not used by bionic in U because riscv64 doesn't have it, but still
# used by legacy apps (http://b/254179267).
renameat(int, const char*, int, const char*)  arm,x86,arm64,x86_64
```

每个条目都引用了一个 Android 错误跟踪器 ID，以记录该例外存在的原因。

**优先级优化：**

来自 `bionic/libc/SECCOMP_PRIORITY.TXT`（第 9-10 行）：

```
futex
ioctl
```

这两个系统调用在 BPF 过滤器中会被优先检查。由于 `futex` 和 `ioctl` 是典型 Android 进程中最频繁被调用的系统调用（futex 用于互斥锁/条件变量操作，ioctl 用于 Binder IPC），优先检查它们可以最小化每次系统调用所执行的 BPF 指令的平均数量。

### 7.2.7 Seccomp 策略安装

Seccomp 过滤器由 Zygote 进程在派生应用程序进程之前安装。其实现位于 `bionic/libc/seccomp/seccomp_policy.cpp`。

来自 `bionic/libc/seccomp/seccomp_policy.cpp`（第 33-94 行）：

```cpp
#if defined __arm__ || defined __aarch64__
#define PRIMARY_ARCH AUDIT_ARCH_AARCH64
static const struct sock_filter* primary_app_filter = arm64_app_filter;
// ...
#define SECONDARY_ARCH AUDIT_ARCH_ARM
static const struct sock_filter* secondary_app_filter = arm_app_filter;
// ...
#elif defined __i386__ || defined __x86_64__
#define PRIMARY_ARCH AUDIT_ARCH_X86_64
// ...
#define SECONDARY_ARCH AUDIT_ARCH_I386
// ...
#elif defined(__riscv)
#define PRIMARY_ARCH AUDIT_ARCH_RISCV64
// ...
#endif
```

过滤器通过检查 seccomp 数据结构中的架构字段，并跳转到对应的过滤器来处理双架构系统（例如，64 位内核运行 32 位应用）：

来自 `bionic/libc/seccomp/seccomp_policy.cpp`（第 128-141 行）：

```cpp
static size_t ValidateArchitectureAndJumpIfNeeded(filter& f) {
    f.push_back(BPF_STMT(BPF_LD|BPF_W|BPF_ABS, arch_nr));
    f.push_back(BPF_JUMP(BPF_JMP|BPF_JEQ|BPF_K, PRIMARY_ARCH, 2, 0));
    f.push_back(BPF_JUMP(BPF_JMP|BPF_JEQ|BPF_K, SECONDARY_ARCH, 1, 0));
    Disallow(f);
    return f.size() - 2;
}
```

**BPF 程序结构：**

```mermaid
graph TD
    A[System Call Entry] --> B{Check Architecture}
    B -->|Primary 64-bit| C{Check Priority Syscalls}
    B -->|Secondary 32-bit| D{Check Priority Syscalls 32-bit}
    B -->|Unknown| E[SECCOMP_RET_TRAP]

    C -->|futex| F[SECCOMP_RET_ALLOW]
    C -->|ioctl| F
    C -->|Other| G{Check Allowlist}

    G -->|In allowlist| F
    G -->|Not in allowlist| H{Check UID/GID Filter}

    H -->|setresuid in range| F
    H -->|Out of range| E

    D -->|In 32-bit allowlist| F2[SECCOMP_RET_ALLOW]
    D -->|Not allowed| E2[SECCOMP_RET_TRAP]

    style E fill:#ffcdd2
    style E2 fill:#ffcdd2
    style F fill:#c8e6c9
    style F2 fill:#c8e6c9
```

系统会生成三种独立的过滤器配置文件：

1. **App 过滤器**——用于常规应用程序进程
2. **App Zygote 过滤器**——用于应用 zygote 进程（由隔离服务使用）
3. **System 过滤器**——用于系统服务器和特权守护进程

过滤器从 C 结构编译为 BPF 字节码，并使用 `prctl(PR_SET_SECCOMP)` 进行安装：

来自 `bionic/libc/seccomp/seccomp_policy.cpp`（第 193-199 行）：

```cpp
static bool install_filter(filter const& f) {
    struct sock_fprog prog = {
        static_cast<unsigned short>(f.size()),
        const_cast<struct sock_filter*>(&f[0]),
    };
    if (prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER, &prog) < 0) {
```

`SECCOMP_RET_TRAP` 动作会向进程发送 SIGSYS 信号，Android 的 debuggerd 会捕获该信号以生成崩溃报告。这样能产生清晰的崩溃报告，指出被禁止的系统调用，有助于调试。

### 7.2.8 VDSO：规避系统调用开销

对于性能最敏感的系统调用，内核提供了 VDSO（虚拟动态共享对象）——一个由内核映射到每个进程地址空间的微小共享库。Bionic 的动态链接器会显式定位并链接 VDSO。

来自 `bionic/linker/linker_main.cpp`（第 184-205 行）：

```cpp
static void add_vdso() {
  ElfW(Ehdr)* ehdr_vdso = reinterpret_cast<ElfW(Ehdr)*>(
      getauxval(AT_SYSINFO_EHDR));
  if (ehdr_vdso == nullptr) {
    return;
  }

  vdso = soinfo_alloc(&g_default_namespace, "[vdso]", nullptr, 0, 0);

  vdso->phdr = reinterpret_cast<ElfW(Phdr)*>(
      reinterpret_cast<char*>(ehdr_vdso) + ehdr_vdso->e_phoff);
  vdso->phnum = ehdr_vdso->e_phnum;
  vdso->base = reinterpret_cast<ElfW(Addr)>(ehdr_vdso);
  vdso->size = phdr_table_get_load_size(vdso->phdr, vdso->phnum);
  vdso->load_bias = get_elf_exec_load_bias(ehdr_vdso);

  if (!vdso->prelink_image() ||
      !vdso->link_image(SymbolLookupList(vdso), vdso, nullptr, nullptr)) {
    __linker_cannot_link(g_argv[0]);
  }

  // Prevent accidental unloads...
  vdso->set_dt_flags_1(vdso->get_dt_flags_1() | DF_1_NODELETE);
  vdso->set_linked();
}
```

VDSO 通过 `AT_SYSINFO_EHDR` 辅助向量条目定位，内核在执行时会将此条目放在进程栈上。链接器将 VDSO 视为其他共享库一样处理——创建 `soinfo` 结构，运行预链接和链接阶段——但 VDSO 的代码完全在用户空间运行，读取内核维护的数据结构来回答诸如“现在几点？”的查询，无需模式切换。

Bionic 中 VDSO 加速的调用：

- `clock_gettime()` —— 调用频率最高的时间函数
- `clock_getres()` —— 时钟分辨率查询
- `gettimeofday()` —— 传统时间查询

---
## 7.3 动态链接器（Dynamic Linker）

### 7.3.1 概述

动态链接器（64 位设备上为 `/system/bin/linker64`，32 位设备上为 `/system/bin/linker`）负责加载 Android 上所有动态链接的可执行文件与共享库。它是内核映射新进程后执行的第一段用户空间代码，其正确运作对系统上每一个原生二进制文件都至关重要。

链接器源码位于 `bionic/linker/`，包含约 50 个源文件，总计超过 7000 行 C++。关键文件如下：

| 文件 | 行数 | 作用 |
|------|-------|---------|
| `linker.cpp` | 3,791 | 核心链接逻辑：库搜索、加载、命名空间管理 |
| `linker_phdr.cpp` | 1,737 | ELF 解析、段加载、地址空间管理 |
| `linker_main.cpp` | 859 | 入口点、初始化、主要链接流程 |
| `linker_relocate.cpp` | 686 | 重定位处理 |
| `linker_namespaces.h` | 183 | 命名空间数据结构 |
| `linker_soinfo.h` | 539 | `soinfo` 结构定义 |
| `linker_config.cpp` | 619 | 配置文件解析器 |
| `dlfcn.cpp` | 357 | `dlopen`/`dlsym` API 界面 |

### 7.3.2 链接器入口点

当内核执行一个动态链接的 ELF 二进制文件时，它会：

1. 映射可执行文件的 PT_LOAD 段
2. 读取 PT_INTERP 段以找到链接器路径（例如 `/system/bin/linker64`）
3. 将链接器映射到进程
4. 设置辅助向量（auxiliary vector，包括 AT_PHDR、AT_ENTRY、AT_BASE 等）
5. 将控制权转交给链接器的入口点

链接器的入口点是 `_start`（用架构相关的汇编编写），它会调用 `__linker_init`。这个函数面临一个自举问题：链接器本身是一个动态链接的二进制文件，在能够重定位其他内容之前，必须先对自身进行重定位。

解决方案是一个两阶段的初始化：

1. **自重定位（Self-relocation）** -- 仅使用位置无关代码（无外部符号引用）处理链接器自身的重定位
2. **主链接（Main link）** -- 加载并链接可执行文件及其所有依赖

### 7.3.3 主链接流程

`bionic/linker/linker_main.cpp` 中的 `linker_main` 函数协调整个链接过程。

从 `bionic/linker/linker_main.cpp`（第 297-525 行）：

```cpp
static ElfW(Addr) linker_main(KernelArgumentBlock& args,
                               const char* exe_to_load) {
  ProtectedDataGuard guard;

  // Sanitize the environment.
  __libc_init_AT_SECURE(args.envp);

  // Initialize system properties
  __system_properties_init();

  // Initialize platform properties.
  platform_properties_init();

  // Register the debuggerd signal handler.
  linker_debuggerd_init();
```

该函数经历以下几个阶段：

```mermaid
graph TD
    A["__linker_init<br/>(Self-relocate)"] --> B["linker_main()"]
    B --> C["Sanitize environment<br/>(AT_SECURE check)"]
    C --> D["Init system properties"]
    D --> E["Init platform properties<br/>(BTI support on ARM64)"]
    E --> F["Register debuggerd handler"]
    F --> G["Parse LD_DEBUG,<br/>LD_LIBRARY_PATH, LD_PRELOAD"]
    G --> H["Load/locate executable"]
    H --> I["Create soinfo for executable"]
    I --> N["Init VDSO<br/>(add_vdso)"]
    N --> J["Init linker config + namespaces"]
    J --> K["Prelink executable<br/>(parse .dynamic section)"]
    K --> L["Load DT_NEEDED + LD_PRELOAD<br/>(BFS dependency walk)"]
    L --> M["Relocate all libraries"]
    M --> O["Finalize static TLS"]
    O --> P["Init CFI shadow"]
    P --> Q["Call .preinit_array"]
    Q --> R["Call .init_array for all libs"]
    R --> S["Return executable entry point"]

    style A fill:#fff3e0
    style H fill:#e8f5e9
    style L fill:#e1f5fe
    style M fill:#f3e5f5
    style R fill:#fce4ec
    style S fill:#c8e6c9
```

**阶段 1：环境与安全**

```cpp
  // These should have been sanitized by __libc_init_AT_SECURE, but the
  // test doesn't cost us anything.
  const char* ldpath_env = nullptr;
  const char* ldpreload_env = nullptr;
  if (!getauxval(AT_SECURE)) {
    ldpath_env = getenv("LD_LIBRARY_PATH");
    ldpreload_env = getenv("LD_PRELOAD");
  }
```

当 `AT_SECURE` 被设置（可执行文件是 setuid/setgid），`LD_LIBRARY_PATH` 和 `LD_PRELOAD` 将被忽略。这可以防止权限提升攻击，即用户设置这些变量向特权进程注入恶意库。

**阶段 2：可执行文件初始化**

从 `bionic/linker/linker_main.cpp`（第 340-358 行）：

```cpp
  const ExecutableInfo exe_info = exe_to_load ?
      load_executable(exe_to_load) :
      get_executable_info(args.argv[0]);

  soinfo* si = soinfo_alloc(&g_default_namespace,
                            exe_info.path.c_str(), &exe_info.file_stat,
                            0, RTLD_GLOBAL);
  somain = si;
  si->phdr = exe_info.phdr;
  si->phnum = exe_info.phdr_count;
  si->set_should_pad_segments(exe_info.should_pad_segments);
  get_elf_base_from_phdr(si->phdr, si->phnum, &si->base, &si->load_bias);
  si->size = phdr_table_get_load_size(si->phdr, si->phnum);
  si->dynamic = nullptr;
  si->set_main_executable();
  init_link_map_head(*si);
  set_bss_vma_name(si);
```

`get_executable_info` 函数从辅助向量（`AT_PHDR`、`AT_PHNUM`、`AT_ENTRY`）读取可执行文件的程序头。内核已经映射了该可执行文件，因此链接器只需找到这些头即可。

`soinfo` 结构是链接器用来存储每个库元数据的数据结构。它从自定义的块分配器（`LinkerTypeAllocator<soinfo>`）中分配，该分配器以页面大小为单位映射内存，从而可以通过 `ProtectedDataGuard` 进行写保护。

**阶段 3：命名空间初始化与依赖加载**

```cpp
  std::vector<android_namespace_t*> namespaces =
      init_default_namespaces(exe_info.path.c_str());

  if (!si->prelink_image()) __linker_cannot_link(g_argv[0]);

  // Load ld_preloads and dependencies.
  for (const ElfW(Dyn)* d = si->dynamic; d->d_tag != DT_NULL; ++d) {
    if (d->d_tag == DT_NEEDED) {
      const char* name = fix_dt_needed(
          si->get_string(d->d_un.d_val), si->get_realpath());
      needed_library_name_list.push_back(name);
    }
  }

  if (!find_libraries(&g_default_namespace, si,
                      needed_library_names, needed_libraries_count,
                      nullptr, &g_ld_preloads, ld_preloads_count,
                      RTLD_GLOBAL, nullptr,
                      true /* add_as_children */, &namespaces)) {
    __linker_cannot_link(g_argv[0]);
  }
```

`prelink_image` 方法解析 `.dynamic` 段，提取符号表、重定位表、DT_NEEDED 条目以及初始化/终止函数。然后 `find_libraries` 函数执行广度优先的依赖遍历，加载每个库并将其添加到适当的命名空间。

**阶段 4：构造函数调用与移交**

```cpp
  si->call_pre_init_constructors();
  si->call_constructors();

  ElfW(Addr) entry = exe_info.entry_point;
  return entry;
```

所有库加载并重定位完成后，链接器按照依赖顺序调用初始化函数（叶子节点优先，根节点最后）。随后返回可执行文件的入口点地址，控制权移交给应用程序。

### 7.3.4 soinfo 结构体

`soinfo` 结构体是链接器对已加载共享库的表示。每个库——包括可执行文件本身、链接器以及 VDSO——都拥有一个。

从 `bionic/linker/linker_soinfo.h`（第 157-248 行）：

```cpp
struct soinfo {
  const ElfW(Phdr)* phdr;
  size_t phnum;
  ElfW(Addr) base;
  size_t size;

  ElfW(Dyn)* dynamic;
  soinfo* next;

 private:
  uint32_t flags_;
  const char* strtab_;
  ElfW(Sym)* symtab_;

  size_t nbucket_;
  size_t nchain_;
  uint32_t* bucket_;
  uint32_t* chain_;

#if defined(USE_RELA)
  ElfW(Rela)* plt_rela_;
  size_t plt_rela_count_;
  ElfW(Rela)* rela_;
  size_t rela_count_;
#else
  ElfW(Rel)* plt_rel_;
  size_t plt_rel_count_;
  ElfW(Rel)* rel_;
  size_t rel_count_;
#endif

  linker_ctor_function_t* preinit_array_;
  size_t preinit_array_count_;
  linker_ctor_function_t* init_array_;
  size_t init_array_count_;
  linker_dtor_function_t* fini_array_;
  size_t fini_array_count_;

  linker_ctor_function_t init_func_;
  linker_dtor_function_t fini_func_;

#if defined(__arm__)
  uint32_t* ARM_exidx;
  size_t ARM_exidx_count;
#endif

  link_map link_map_head;
  bool constructors_called;
  ElfW(Addr) load_bias;
  bool has_DT_SYMBOLIC;
};
```

`flags_` 字段中的关键标志：

| 标志 | 值 | 含义 |
|------|-------|---------|
| `FLAG_LINKED` | 0x00000001 | 库已完全链接 |
| `FLAG_EXE` | 0x00000004 | 这是主可执行文件 |
| `FLAG_LINKER` | 0x00000010 | 这是链接器自身 |
| `FLAG_GNU_HASH` | 0x00000040 | 使用 GNU 哈希表 |
| `FLAG_MAPPED_BY_CALLER` | 0x00000080 | 内存由外部提供 |
| `FLAG_IMAGE_LINKED` | 0x00000100 | `link_image` 已运行 |
| `FLAG_PRELINKED` | 0x00000400 | `prelink_image` 已运行 |
| `FLAG_GLOBALS_TAGGED` | 0x00000800 | MTE 全局变量已标记 |

`soinfo` 结构体通过 `next` 指针组成单链表，由 `solist_add_soinfo` 和 `solist_remove_soinfo` 维护。链表顺序如下：

1. 主可执行文件 (`somain`)
2. 链接器自身 (`solinker`)
3. VDSO（如果存在）
4. 所有其他库（按加载顺序）

### 7.3.5 ELF 加载：ElfReader 类

`bionic/linker/linker_phdr.cpp` 中的 `ElfReader` 类处理读取和映射 ELF 文件到内存的具体机制。

**读取 ELF 文件：**

从 `bionic/linker/linker_phdr.cpp`（第 171-208 行）：

```cpp
bool ElfReader::Read(const char* name, int fd, off64_t file_offset,
                     off64_t file_size) {
  if (did_read_) {
    return true;
  }
  name_ = name;
  fd_ = fd;
  file_offset_ = file_offset;
  file_size_ = file_size;

  if (ReadElfHeader() &&
      VerifyElfHeader() &&
      ReadProgramHeaders() &&
      CheckProgramHeaderAlignment() &&
      ReadSectionHeaders() &&
      ReadDynamicSection() &&
      ReadPadSegmentNote()) {
    did_read_ = true;
  }
  // ...
  return did_read_;
}
```

读取阶段执行验证并读取元数据：

```mermaid
graph TD
    A["ReadElfHeader()"] --> B["VerifyElfHeader()"]
    B --> C["ReadProgramHeaders()"]
    C --> D["CheckProgramHeaderAlignment()"]
    D --> E["ReadSectionHeaders()"]
    E --> F["ReadDynamicSection()"]
    F --> G["ReadPadSegmentNote()"]
    G --> H["16KiB compat check"]

    B -->|"Bad magic"| X["DL_ERR: bad ELF magic"]
    B -->|"Wrong class"| Y["DL_ERR: 32-bit vs 64-bit"]
    B -->|"Wrong machine"| Z["DL_ERR: wrong architecture"]

    style X fill:#ffcdd2
    style Y fill:#ffcdd2
    style Z fill:#ffcdd2
```

**ELF 头验证：**

从 `bionic/linker/linker_phdr.cpp`（第 271-340 行）：

```cpp
bool ElfReader::VerifyElfHeader() {
  if (memcmp(header_.e_ident, ELFMAG, SELFMAG) != 0) {
    DL_ERR("\"%s\" has bad ELF magic", name_.c_str());
    return false;
  }

  int elf_class = header_.e_ident[EI_CLASS];
#if defined(__LP64__)
  if (elf_class != ELFCLASS64) {
    if (elf_class == ELFCLASS32) {
      DL_ERR("\"%s\" is 32-bit instead of 64-bit", name_.c_str());
    }
    return false;
  }
#endif

  if (header_.e_type != ET_DYN) {
    DL_ERR("\"%s\" has unexpected e_type: %d", name_.c_str(), header_.e_type);
    return false;
  }

  if (header_.e_machine != GetTargetElfMachine()) {
    DL_ERR("\"%s\" is for %s instead of %s",
           name_.c_str(),
           EM_to_string(header_.e_machine),
           EM_to_string(GetTargetElfMachine()));
    return false;
  }
  return true;
}
```

`GetTargetElfMachine()` 函数根据编译时架构返回预期的 ELF 机器类型：

```cpp
static int GetTargetElfMachine() {
#if defined(__arm__)
  return EM_ARM;
#elif defined(__aarch64__)
  return EM_AARCH64;
#elif defined(__i386__)
  return EM_386;
#elif defined(__riscv)
  return EM_RISCV;
#elif defined(__x86_64__)
  return EM_X86_64;
#endif
}
```

注意链接器要求 `e_type == ET_DYN`。这意味着 Android 仅加载位置无关可执行文件（PIE，Position-Independent Executables）。出于安全原因（ASLR 有效性），非 PIE 支持在 API 级别 21 中已被移除：

```cpp
if (elf_hdr->e_type != ET_DYN) {
    __linker_error("error: Android only supports position-independent "
                   "executables (-fPIE)");
}
```

**将段加载到内存：**

从 `bionic/linker/linker_phdr.cpp`（第 211-238 行）：

```cpp
bool ElfReader::Load(address_space_params* address_space) {
  CHECK(did_read_);
  if (did_load_) {
    return true;
  }
  bool reserveSuccess = ReserveAddressSpace(address_space);
  if (reserveSuccess && LoadSegments() && FindPhdr() &&
      FindGnuPropertySection()) {
    did_load_ = true;
#if defined(__aarch64__)
    if (note_gnu_property_.IsBTICompatible()) {
      did_load_ =
          (phdr_table_protect_segments(phdr_table_, phdr_num_, load_bias_,
               should_pad_segments_, should_use_16kib_app_compat_,
               &note_gnu_property_) == 0);
    }
#endif
  }
  return did_load_;
}
```

加载阶段：

1. **ReserveAddressSpace** — 通过 `mmap(PROT_NONE)` 为所有 PT_LOAD 段分配连续的虚拟地址范围。
2. **LoadSegments** — 将文件中的每个 PT_LOAD 段以适当的权限映射到预留范围。
3. **FindPhdr** — 在映射后的镜像内定位程序头表。
4. **FindGnuPropertySection** — 读取 `.note.gnu.property`，用于 AArch64 上的 BTI（分支目标识别，Branch Target Identification）兼容性。
5. **BTI 保护** — 如果库兼容 BTI，对可执行段应用 `PROT_BTI`。

**带 ASLR 增强的地址空间预留：**

从 `bionic/linker/linker_phdr.cpp`（第 591-643 行）：

```cpp
static void* ReserveWithAlignmentPadding(size_t size, size_t mapping_align,
                                         size_t start_align,
                                         void** out_gap_start,
                                         size_t* out_gap_size) {
  // ...
#if defined(__LP64__)
  size_t first_byte = reinterpret_cast<size_t>(
      __builtin_align_up(mmap_ptr, mapping_align));
  size_t last_byte = reinterpret_cast<size_t>(
      __builtin_align_down(mmap_ptr + mmap_size, mapping_align) - 1);
  if (first_byte / kGapAlignment != last_byte / kGapAlignment) {
    // This library crosses a 2MB boundary and will fragment a new huge
    // page. Insert a random number of inaccessible huge pages before it
    // to improve address randomization and make it harder to locate this
    // library code by probing.
    munmap(mmap_ptr, mmap_size);
    mapping_align = std::max(mapping_align, kGapAlignment);
    gap_size = kGapAlignment *
        (__libc_arc4random_uniform_or_zero(kMaxGapUnits - 1) + 1);
    // ... re-mmap with room for the gap ...
  }
#endif
```

这段代码实现了 ASLR 增强：当库的映射跨越 2MB（PMD 大小）边界时，链接器会在库之前插入随机数量的不可访问的 2MB 页面。这使得攻击者通过探测可读内存映射来定位库代码变得更加困难。间隙大小是随机的（1 到 32 个 2MB 单元），每次加载库都不同。注意这里使用了 `__libc_arc4random_uniform_or_zero`：这个辅助函数处理了第一阶段初始化的特殊情况（此时 `arc4random` 不可用，因为 `/dev/urandom` 尚未挂载），通过返回零而不是崩溃，使得同一条代码路径能在早期启动和运行时都正常工作。

### 7.3.6 加载基址与虚拟地址计算

ELF 加载中的一个核心概念是**加载基址（load bias）**：

来自 `bionic/linker/linker_phdr.cpp` 的文档注释（第 74-149 行）：

```
An ELF file's program header table contains one or more PT_LOAD
segments, which corresponds to portions of the file that need to
be mapped into the process' address space.

Each loadable segment has the following important properties:
    p_offset  -> segment file offset
    p_filesz  -> segment file size
    p_memsz   -> segment memory size (always >= p_filesz)
    p_vaddr   -> segment's virtual address
    p_flags   -> segment flags (e.g. readable, writable, executable)
    p_align   -> segment's alignment

The load_bias must be added to any p_vaddr value read from the ELF
file to determine the corresponding memory address.

    load_bias = phdr0_load_address - page_start(phdr0->p_vaddr)
```

加载基址是第一个段实际映射到的地址与其“期望”地址（p_vaddr）之间的差值。由于所有段保持相对位置不变，将任何 p_vaddr 加上加载基址即可得到实际内存地址：

```
actual_address = p_vaddr + load_bias
```

计算过程：

从 `bionic/linker/linker_phdr.cpp`（第 516-553 行）：

```cpp
size_t phdr_table_get_load_size(const ElfW(Phdr)* phdr_table,
                                 size_t phdr_count,
                                 ElfW(Addr)* out_min_vaddr,
                                 ElfW(Addr)* out_max_vaddr) {
  ElfW(Addr) min_vaddr = UINTPTR_MAX;
  ElfW(Addr) max_vaddr = 0;

  for (size_t i = 0; i < phdr_count; ++i) {
    const ElfW(Phdr)* phdr = &phdr_table[i];
    if (phdr->p_type != PT_LOAD) {
      continue;
    }
    if (phdr->p_vaddr < min_vaddr) {
      min_vaddr = phdr->p_vaddr;
    }
    if (phdr->p_vaddr + phdr->p_memsz > max_vaddr) {
      max_vaddr = phdr->p_vaddr + phdr->p_memsz;
    }
  }

  min_vaddr = page_start(min_vaddr);
  max_vaddr = page_end(max_vaddr);

  return max_vaddr - min_vaddr;
}
```

### 7.3.7 16KiB 页面大小兼容性

Android 正从 4KiB 页面大小过渡到 16KiB。链接器包含兼容逻辑，用于在 16KiB 页面设备上加载 4KiB 对齐的库：

从 `bionic/linker/linker_phdr.cpp`（第 194-206 行）：

```cpp
auto compat_prop_val =
    ::android::base::GetProperty("bionic.linker.16kb.app_compat.enabled", "false");

using ::android::base::ParseBool;
using ::android::base::ParseBoolResult;

should_use_16kib_app_compat_ =
    ParseBool(compat_prop_val) == ParseBoolResult::kTrue || get_16kb_appcompat_mode();

if (compat_prop_val == "fatal") {
  dlopen_16kib_err_is_fatal_ = true;
}
```

在兼容模式下，链接器将 ELF 段读入可写的预留区域，而不是直接使用 `mmap()`，因为 `mmap()` 要求映射与系统页面大小（16KiB）对齐，而库的段可能仅对齐到 4KiB。兼容逻辑现已足够庞大，因此它独立于主 `linker_phdr.cpp`，存在于自己的翻译单元 `bionic/linker/linker_phdr_16kib_compat.cpp` 中。

这由系统属性 `bionic.linker.16kb.app_compat.enabled` 和表明库支持段填充以实现页面大小迁移的 ELF note（`NT_ANDROID_TYPE_PAD_SEGMENT`）控制。将属性设置为字符串 `"fatal"` 会导致失败的兼容 `dlopen` 终止而非降级，这对于在测试中捕获未填充的库非常有用。

**细粒度保护与 RWX 回退：**

由于 4KiB 对齐的段边界可能落在 16KiB 页面的中间，兼容加载器有时无法为每个页面赋予不同的 R-X / RW 权限：单个 16KiB 页面可能同时跨越代码段和数据段。当加载器无法精确满足段权限时，会发出警告并回退为将跨越区域映射为 RWX：

从 `bionic/linker/linker_phdr_16kib_compat.cpp`（第 392-395 行）：

```cpp
void ElfReader::SetupRWXAppCompat() {
  // Warn and fallback to RWX mapping
  // ...
  DL_WARN("\"%s\": RX|RW compat loading failed, falling back to RWX compat: "
          "load segments [%s]", name_.c_str(), ...);
```

Android 17 收紧了这一回退策略。加载器不再将整个跨越区域保持为可写可执行，而是在对齐允许的范围内尽可能精确地保护段的*中间*页面，并在重定位完成后恢复原始权限。`soinfo::protect_16kib_app_compat_middle_pages()` 方法（位于同一文件）实现了这一点，将 RWX 窗口缩小到仅真正跨越权限边界的页面。这就是“16KiB 应用兼容 RWX 回退的细粒度保护”工作，Bionic 测试套件中的 `RWX_MiddlePageProtection` 回归测试保护着这一机制。

### 7.3.8 重定位处理

所有段映射完成后，链接器必须处理**重定位（relocations）**——对代码和数据进行的修补，这些修补编码了对符号的引用，而符号的地址在加载时才知道。

重定位引擎位于 `bionic/linker/linker_relocate.cpp`。

从 `bionic/linker/linker_relocate.cpp`（第 63-95 行）：

```cpp
class Relocator {
 public:
  Relocator(const VersionTracker& version_tracker,
            const SymbolLookupList& lookup_list)
      : version_tracker(version_tracker), lookup_list(lookup_list)
  {}

  soinfo* si = nullptr;
  const char* si_strtab = nullptr;
  size_t si_strtab_size = 0;
  ElfW(Sym)* si_symtab = nullptr;

  const VersionTracker& version_tracker;
  const SymbolLookupList& lookup_list;

  // Cache key/value for repeated symbol lookups
  ElfW(Word) cache_sym_val = 0;
  const ElfW(Sym)* cache_sym = nullptr;
  soinfo* cache_si = nullptr;
  // ...
};
```

`Relocator` 类为处理库的重定位维护状态。符号缓存（第 78-81 行）是一项关键优化：库中的许多重定位引用相同的符号，缓存避免了重复的哈希表查找。

**重定位模式：**

从 `bionic/linker/linker_relocate.cpp`（第 132-139 行）：

```cpp
enum class RelocMode {
  // Fast path for JUMP_SLOT relocations.
  JumpTable,
  // Fast path for typical relocations: ABSOLUTE, GLOB_DAT, or RELATIVE.
  Typical,
  // Handle all relocation types, including text sections and statistics.
  General,
};
```

链接器使用 `RelocMode` 的模板特化来生成三个版本的重定位循环。`JumpTable` 和 `Typical` 模式是优化的快速路径，处理绝大多数重定位。`General` 模式处理罕见情况，如 TLS 重定位、文本重定位（仅 32 位）和 IFUNC。

**处理单个重定位：**

从 `bionic/linker/linker_relocate.cpp`（第 163-176 行）：

```cpp
template <RelocMode Mode>
static bool process_relocation_impl(Relocator& relocator,
                                     const rel_t& reloc) {
  void* const rel_target = reinterpret_cast<void*>(
      relocator.si->apply_memtag_if_mte_globals(
          reloc.r_offset + relocator.si->load_bias));
  const uint32_t r_type = ELFW(R_TYPE)(reloc.r_info);
  const uint32_t r_sym = ELFW(R_SYM)(reloc.r_info);

  soinfo* found_in = nullptr;
  const ElfW(Sym)* sym = nullptr;
  const char* sym_name = nullptr;
  ElfW(Addr) sym_addr = 0;

  if (r_sym != 0) {
    sym_name = relocator.get_string(
        relocator.si_symtab[r_sym].st_name);
  }
```

对于每个重定位条目，链接器：

1. 计算目标地址（偏移量 + load_bias）
2. 提取重定位类型和符号索引
3. 在字符串表中查找符号名
4. 解析符号到地址
5. 应用重定位（将解析出的地址写入目标）

**带缓存的符号查找：**

从 `bionic/linker/linker_relocate.cpp`（第 100-130 行）：

```cpp
static inline bool lookup_symbol(Relocator& relocator, uint32_t r_sym,
                                  const char* sym_name,
                                  soinfo** found_in,
                                  const ElfW(Sym)** sym) {
  if (r_sym == relocator.cache_sym_val) {
    *found_in = relocator.cache_si;
    *sym = relocator.cache_sym;
    count_relocation_if<DoLogging>(kRelocSymbolCached);
  } else {
    const version_info* vi = nullptr;
    if (!relocator.si->lookup_version_info(
            relocator.version_tracker, r_sym, sym_name, &vi)) {
      return false;
    }

    soinfo* local_found_in = nullptr;
    const ElfW(Sym)* local_sym = soinfo_do_lookup(
        sym_name, vi, &local_found_in, relocator.lookup_list);

    relocator.cache_sym_val = r_sym;
    relocator.cache_si = local_found_in;
    relocator.cache_sym = local_sym;
    *found_in = local_found_in;
    *sym = local_sym;
  }

  if (*sym == nullptr) {
    if (ELF_ST_BIND(relocator.si_symtab[r_sym].st_info) != STB_WEAK) {
      DL_ERR("cannot locate symbol \"%s\" referenced by \"%s\"",
             sym_name, relocator.si->get_realpath());
      return false;
    }
  }
  return true;
}
```

查找使用版本信息（ELF 符号版本控制）（如果可用），这使得库可以导出同一符号的多个版本。这也是 libc 能够在不破坏向后兼容性的情况下演进其 API 的方式。

**重定位统计：**

```cpp
void print_linker_stats() {
  LD_DEBUG(statistics,
           "RELO STATS: %s: %d abs, %d rel, %d symbol (%d cached)",
           g_argv[0],
           linker_stats.count[kRelocAbsolute],
           linker_stats.count[kRelocRelative],
           linker_stats.count[kRelocSymbol],
           linker_stats.count[kRelocSymbolCached]);
}
```

通过 `LD_DEBUG=statistics` 启用的这些统计信息揭示了重定位工作量。一个典型的 Android 应用在启动期间可能处理数万个重定位。符号缓存通常达到 80% 以上的命中率，显著减少启动时间。

### 7.3.9 符号解析

符号解析是根据名称查找符号定义的过程。链接器支持两种哈希表格式：

1. **ELF 哈希**（经典的 `DT_HASH`）— 原始的 ELF 哈希表
2. **GNU 哈希**（`DT_GNU_HASH`）— 一种更高效的格式，使用布隆过滤器（Bloom filter）进行快速拒绝

从 `bionic/linker/linker_soinfo.h`（第 80-98 行）：

```cpp
struct SymbolLookupLib {
  uint32_t gnu_maskwords_ = 0;
  uint32_t gnu_shift2_ = 0;
  ElfW(Addr)* gnu_bloom_filter_ = nullptr;

  const char* strtab_;
  size_t strtab_size_;
  const ElfW(Sym)* symtab_;
  const ElfW(Versym)* versym_;

  const uint32_t* gnu_chain_;
  size_t gnu_nbucket_;
  uint32_t* gnu_bucket_;

  soinfo* si_ = nullptr;

  bool needs_sysv_lookup() const {
    return si_ != nullptr && gnu_bloom_filter_ == nullptr;
  }
};
```

`SymbolLookupLib` 结构体从库中预先提取出符号查找所需的全部字段，避免重定位循环中重复的指针追逐。`needs_sysv_lookup()` 方法仅在缺少 GNU 哈希表（越来越罕见）的库上返回 true。

**GNU 哈希布隆过滤器：**

GNU 哈希表包含一个布隆过滤器，使得链接器能够快速拒绝查找在某个库中肯定不存在的符号。这特别有效，因为大多数符号仅在少数几个库中定义，因此大部分在其他库中的查找都会被布隆过滤器拒绝，无需检查哈希链。

**符号查找顺序：**

`SymbolLookupList` 类定义了搜索库的顺序：

```cpp
class SymbolLookupList {
  std::vector<SymbolLookupLib> libs_;
  SymbolLookupLib sole_lib_;
  const SymbolLookupLib* begin_;
  const SymbolLookupLib* end_;
  size_t slow_path_count_ = 0;
  // ...
};
```

对于带有 `DT_SYMBOLIC` 的库，首先搜索其自身的符号表。否则，顺序遵循标准 ELF 规则：首先是全局作用域（所有以 RTLD_GLOBAL 加载的库），然后是本地作用域（该库及其依赖项）。

### 7.3.10 库搜索与加载

当链接器需要加载一个库时（无论是从 DT_NEEDED 还是 dlopen），它会按照定义的顺序在多个位置进行搜索。

从 `bionic/linker/linker.cpp`（第 1051-1082 行）：

```cpp
static int open_library(android_namespace_t* ns,
                        ZipArchiveCache* zip_archive_cache,
                        const char* name, soinfo *needed_by,
                        off64_t* file_offset, std::string* realpath) {
  // If the name contains a slash, open directly
  if (strchr(name, '/') != nullptr) {
    return open_library_at_path(zip_archive_cache, name,
                                 file_offset, realpath);
  }

  // 1. LD_LIBRARY_PATH has the highest priority
  int fd = open_library_on_paths(zip_archive_cache, name, file_offset,
                                  ns->get_ld_library_paths(), realpath);

  // 2. Try the DT_RUNPATH, and verify accessibility
  if (fd == -1 && needed_by != nullptr) {
    fd = open_library_on_paths(zip_archive_cache, name, file_offset,
                                needed_by->get_dt_runpath(), realpath);
    if (fd != -1 && !ns->is_accessible(*realpath)) {
      close(fd);
      fd = -1;
    }
  }

  // 3. Search the namespace's default paths
  if (fd == -1) {
    fd = open_library_on_paths(zip_archive_cache, name, file_offset,
                                ns->get_default_library_paths(), realpath);
  }

  return fd;
}
```

搜索顺序为：

```mermaid
graph TD
    A["Library name<br/>(e.g., libfoo.so)"] --> B{Contains '/'?}
    B -->|Yes| C["Open directly at path"]
    B -->|No| D["Search LD_LIBRARY_PATH"]
    D -->|Found| Z["Return fd"]
    D -->|Not found| E["Search DT_RUNPATH<br/>(from requesting library)"]
    E -->|Found + accessible| Z
    E -->|Not found| F["Search namespace<br/>default paths"]
    F -->|Found| Z
    F -->|Not found| G["Search linked<br/>namespaces"]
    G -->|Found + shared| Z
    G -->|Not found| H["DL_ERR: library not found"]

    style Z fill:#c8e6c9
    style H fill:#ffcdd2
```

**从 APK 文件（ZIP）加载：**

Android 链接器的一个独特功能是能够直接从 APK 文件（即 ZIP 归档）加载共享库。从 `bionic/linker/linker.cpp`（第 927-996 行）：

```cpp
static int open_library_in_zipfile(ZipArchiveCache* zip_archive_cache,
                                    const char* const input_path,
                                    off64_t* file_offset,
                                    std::string* realpath) {
  // Treat an '!/' separator inside a path as the separator between
  // the zip file name and the subdirectory to search within it.
  const char* const separator = strstr(path, kZipFileSeparator);
  // ...
  ZipEntry entry;
  if (FindEntry(handle, file_path, &entry) != 0) {
    close(fd);
    return -1;
  }

  // Check if it is properly stored (not compressed, page-aligned)
  if (entry.method != kCompressStored ||
      (entry.offset % page_size()) != 0) {
    close(fd);
    return -1;
  }

  *file_offset = entry.offset;
  return fd;
}
```

库必须在 ZIP 文件中以未压缩且页面对齐的方式存储。链接器打开 APK，找到条目，并返回一个带有库数据偏移量的文件描述符。路径语法使用 `!/` 作为分隔符：`/data/app/com.example/base.apk!/lib/arm64-v8a/libfoo.so`。

### 7.3.11 依赖遍历与加载顺序

`find_libraries` 函数（在 `linker.cpp` 中）对依赖树执行广度优先遍历。BFS 顺序确保依赖项在其使用者之前被加载。

从 `bionic/linker/linker.cpp`（第 703-741 行）：

```cpp
template<typename F>
static bool walk_dependencies_tree(soinfo* root_soinfo, F action) {
  SoinfoLinkedList visit_list;
  SoinfoLinkedList visited;

  visit_list.push_back(root_soinfo);

  soinfo* si;
  while ((si = visit_list.pop_front()) != nullptr) {
    if (visited.contains(si)) {
      continue;
    }

    walk_action_result_t result = action(si);

    if (result == kWalkStop) {
      return false;
    }

    visited.push_back(si);

    if (result != kWalkSkip) {
      si->get_children().for_each([&](soinfo* child) {
        visit_list.push_back(child);
      });
    }
  }

  return true;
}
```

此 BFS 遍历器用于：

- 加载依赖项（`find_libraries`）
- `dlsym(RTLD_DEFAULT)` 全局符号查找
- `dlsym(handle)` 基于句柄的符号查找
- 构造函数调用排序

三种可能的动作结果（`kWalkStop`、`kWalkContinue`、`kWalkSkip`）使遍历器既能用于搜索（找到时停止）也能用于遍历（访问所有内容）操作。

### 7.3.12 dlopen/dlsym/dlclose API

应用程序在运行时通过 `dl*` 系列函数与链接器交互。这些函数通过 `dlfcn.cpp` 公开：

从 `bionic/linker/dlfcn.cpp`（第 49-99 行）：

```cpp
extern "C" {
android_namespace_t* __loader_android_create_namespace(
    const char* name,
    const char* ld_library_path,
    const char* default_library_path,
    uint64_t type,
    const char* permitted_when_isolated_path,
    android_namespace_t* parent_namespace,
    const void* caller_addr) __LINKER_PUBLIC__;

void* __loader_android_dlopen_ext(
    const char* filename,
    int flags,
    const android_dlextinfo* extinfo,
    const void* caller_addr) __LINKER_PUBLIC__;

void* __loader_dlopen(
    const char* filename,
    int flags,
    const void* caller_addr) __LINKER_PUBLIC__;

void* __loader_dlsym(
    void* handle,
    const char* symbol,
    const void* caller_addr) __LINKER_PUBLIC__;

int __loader_dlclose(void* handle) __LINKER_PUBLIC__;
```

所有函数都接受一个 `caller_addr` 参数，链接器使用它来确定命名空间上下文。通过检查哪个 `soinfo` 包含调用者的地址，链接器可以确定调用者属于哪个命名空间，并在该命名空间中搜索请求的库。

**Android 特定扩展：**

`android_dlopen_ext` 提供了超出标准 `dlopen` 的能力：

- `ANDROID_DLEXT_FORCE_LOAD` — 即使已加载也强制加载
- `ANDROID_DLEXT_USE_LIBRARY_FD` — 从显式文件描述符加载
- `ANDROID_DLEXT_RESERVED_ADDRESS` — 加载到指定地址
- `ANDROID_DLEXT_USE_NAMESPACE` — 加载到特定命名空间

### 7.3.13 受保护的数据与安全

链接器保护其内部数据结构免受破坏：

从 `bionic/linker/linker.cpp`（第 468-491 行）：

```cpp
ProtectedDataGuard::ProtectedDataGuard() {
  if (ref_count_++ == 0) {
    protect_data(PROT_READ | PROT_WRITE);
  }
  if (ref_count_ == 0) { // overflow
    async_safe_fatal("Too many nested calls to dlopen()");
  }
}

ProtectedDataGuard::~ProtectedDataGuard() {
  if (--ref_count_ == 0) {
    protect_data(PROT_READ);
  }
}

void ProtectedDataGuard::protect_data(int protection) {
  g_soinfo_allocator.protect_all(protection);
  g_soinfo_links_allocator.protect_all(protection);
  g_namespace_allocator.protect_all(protection);
  g_namespace_list_allocator.protect_all(protection);
}
```

所有四个分配器（soinfo、soinfo 链接、命名空间、命名空间链接）都通过只读内存映射受到保护。修改任何链接器数据之前，必须获取一个 `ProtectedDataGuard`（通过 RAII 模式）。这是一项深度防御措施：如果攻击者破坏链接器数据结构，链接器将以 SIGSEGV（访问违例）崩溃，而不是执行攻击者控制的代码。

### 7.3.14 链接器配置

链接器从以下多个位置之一读取其配置：

从 `bionic/linker/linker.cpp`（第 98-103 行）：

```cpp
static const char* const kLdConfigArchFilePath =
    "/system/etc/ld.config." ABI_STRING ".txt";
static const char* const kLdConfigFilePath =
    "/system/etc/ld.config.txt";
static const char* const kLdConfigVndkLiteFilePath =
    "/system/etc/ld.config.vndk_lite.txt";
static const char* const kLdGeneratedConfigFilePath =
    "/linkerconfig/ld.config.txt";
```

首选来源是由 `linkerconfig` 工具生成（参见第 7.4 节）的 `/linkerconfig/ld.config.txt` 中的配置。该文件定义了命名空间、它们的搜索路径、允许的路径以及命名空间间的链接。

配置文件格式使用 INI 风格的节：

```ini
[default]
namespace.default.search.paths = /system/${LIB}
namespace.default.permitted.paths = /system/${LIB}/hw
namespace.default.isolated = true

namespace.default.links = vndk,system
namespace.default.link.vndk.shared_libs = libcutils.so:libbase.so
namespace.default.link.system.shared_libs = libc.so:libm.so:libdl.so
```

`bionic/linker/linker_config.cpp` 中的 `ConfigParser` 类解析此格式，支持赋值（`=`）、追加（`+=`）和节（`[name]`）指令。

### 7.3.15 完整的 ELF 加载流水线

以下是从 `dlopen("libfoo.so")` 到执行的完整流程：

```mermaid
graph TD
    A["dlopen('libfoo.so', RTLD_NOW)"] --> B["Determine caller namespace"]
    B --> C["Search library paths"]
    C --> D["Open file descriptor"]
    D --> E["Check if already loaded<br/>(by inode or realpath)"]
    E -->|Already loaded| F["Increment refcount, return handle"]
    E -->|Not loaded| G["ElfReader::Read()"]

    G --> G1["ReadElfHeader()"]
    G1 --> G2["VerifyElfHeader()"]
    G2 --> G3["ReadProgramHeaders()"]
    G3 --> G4["ReadSectionHeaders()"]
    G4 --> G5["ReadDynamicSection()"]
    G5 --> G6["ReadPadSegmentNote()"]

    G6 --> H["ElfReader::Load()"]
    H --> H1["ReserveAddressSpace()"]
    H1 --> H2["LoadSegments()"]
    H2 --> H3["FindPhdr()"]
    H3 --> H4["FindGnuPropertySection()"]

    H4 --> I["Create soinfo"]
    I --> J["prelink_image()<br/>(parse .dynamic)"]
    J --> K["Load DT_NEEDED<br/>(recursive BFS)"]
    K --> L["link_image()<br/>(process relocations)"]
    L --> M["call_constructors()<br/>(.init_array)"]
    M --> N["Return handle"]

    style A fill:#e1f5fe
    style N fill:#c8e6c9
```

---
## 7.4 VNDK 与链接器（Linker）命名空间

### 7.4.1 Treble 命名空间问题

Android 的 Treble 架构（自 Android 8.0 引入）将 **平台（platform）** 与 **厂商（vendor）** 实现分离。其目标是允许平台独立于厂商代码进行更新。但原生库带来了一个挑战：如果厂商库和平台库都链接到 `libutils.so`，它们可能需要该库的不同版本。

解决方案是 **链接器命名空间**——链接器的一种机制，可将不同的库集合隔离，使它们无法看到彼此的符号。

### 7.4.2 android_namespace_t 结构体

来自 `bionic/linker/linker_namespaces.h`（第 72-183 行）：

```cpp
struct android_namespace_t {
  std::string name_;
  bool is_isolated_;
  bool is_also_used_as_anonymous_;
  bool is_visible_;
  // ...
  std::vector<std::string> default_library_paths_;
  std::vector<std::string> permitted_paths_;
  std::vector<android_namespace_link_t> linked_namespaces_;
  std::vector<std::string> allowed_libs_;
  // ...
};
```

关键概念：

- **隔离命名空间（Isolated namespace）**：当 `is_isolated_` 为 true 时，命名空间只能从其 `default_library_paths_` 和 `permitted_paths_` 中加载库。这可以防止厂商代码意外加载平台库。
- **命名空间链接（Namespace links）**：一个命名空间中的库可通过链接对另一个命名空间可见。每个链接指定共享哪些库：

```cpp
struct android_namespace_link_t {
  std::string ns_name_;
  std::string shared_lib_sonames_;
  bool allow_all_shared_libs_;
};
```

- **允许的库（Allowed libs）**：一个额外的过滤器，决定哪些库可以加载到命名空间中，无论路径如何。

### 7.4.3 命名空间架构
标准的 Android 命名空间拓扑结构如下：

```mermaid
graph TD
    system[system/default]
    vendor[vendor/default]
    vndk[VNDK]
    sphal[sphal]
    rs[RenderScript]
    apex_vndk[com.android.vndk.vXX]

    system -->|LL-NDK libs| vendor
    vendor -->|VNDK-core libs| vndk
    vendor -->|VNDK-SP libs| sphal
    vndk -->|VNDK-core libs| apex_vndk
    vendor -->|libRS_internal.so| rs
```

### 7.4.4 VNDK 库类别

VNDK（Vendor NDK）定义了四类库：

来自 `build/soong/cc/vndk.go`（第 23-29 行）：

```go
const (
    llndkTag   = "llndk"
    vndkTag    = "vndk"
    vndkSpTag  = "vndksp"
    vndkPrivTag = "vndkprivate"
)
```

| 类别 | 描述 | 示例库 |
|----------|-------------|-------------------|
| **LL-NDK** | 低级 NDK（Low-Level NDK）；始终对厂商可用 | `libc.so`、`libm.so`、`libdl.so`、`liblog.so` |
| **VNDK-core** | 核心 VNDK（Core VNDK）；对厂商可用，但需版本化 | `libcutils.so`、`libbase.so`、`libutils.so` |
| **VNDK-SP** | 同进程 VNDK（Same-Process VNDK）；加载到框架进程中 | `libhardware.so`、`libhidlbase.so` |
| **VNDK-private** | 仅对其他 VNDK 模块可用，不直接对厂商开放 | 内部 VNDK 实现库 |

构建系统中的 `VndkProperties` 结构体定义了库如何声明其 VNDK 成员资格：

来自 `build/soong/cc/vndk.go`（第 45-76 行）：

```go
type VndkProperties struct {
    // ...
    Llndk struct {
        Stable_version *string `android:"arch_variant"`
    }
    Vndk struct {
        Enabled *bool `android:"arch_variant"`
    }
    Vndksp struct {
        Enabled *bool `android:"arch_variant"`
    }
    Vndkprivate struct {
        Enabled *bool `android:"arch_variant"`
    }
}
```

### 7.4.5 VNDK APEX 与快照（Snapshots）

上述 VNDK 类别描述了库；版本化的 VNDK 被 *打包* 为 APEX，以便设备可以携带与特定供应商映像编译时匹配的 VNDK 构建。该包即 `packages/modules/vndk` 下的 `com.android.vndk` 模块。其 `apex/apex_manifest.json` 将其命名为 `com.android.vndk`，并且 `apex/Android.bp` 为每个支持的 VNDK 版本声明了一个 `apex_vndk` 捆绑包，例如：

```json
apex_vndk {
    name: "com.android.vndk.v31",
    vndk_version: "31",
    defaults: ["vndk-apex-defaults"],
}
```

`apex_vndk` 是一个专用的 Soong 模块类型。正如 `build/soong/apex/vndk.go`（第 30-32 行）的头部注释所述，它“创建了一个特殊的变体 apex 模块，其中仅包含 VNDK 库”；当设置了 `vndk_version` 时，该版本的 VNDK 库会自动收集，省略时则使用 `current` 版本。因此，每个捆绑包将特定 API 级别的 VNDK 冻结快照打包到 `/apex/com.android.vndk.vXX/` 中（即第 7.4.3 节拓扑图中显示的 `com.android.vndk.vXX` APEX 命名空间）。

`apex/Android.bp` 中的几个属性值得注意：

- 这些捆绑包共享 `vndk-apex-defaults`，其中设置了 `updatable: false`——VNDK APEX 是不可更新的 APEX，它被烘焙到映像中，而非通过网络分发，因为供应商代码是针对固定的快照构建的。
- 每个版本都有 `system_ext_specific: true`，因此 APEX 从 `system_ext` 分区安装。
- 版本化的名称（例如 AOSP 17 中的 `com.android.vndk.v31` ... `com.android.vndk.v34`）允许一个系统映像携带多个快照，这样针对较旧 VNDK 构建的供应商分区就可以在较新的系统上运行。

当供应商进程加载版本化的 VNDK 库时，链接器会从匹配的 `com.android.vndk.vXX` APEX 命名空间而不是 `/system` 中解析，这使得平台可以自由地独立更新这些库的自身副本。

### 7.4.6 linkerconfig 工具

`system/linkerconfig/` 工具在启动时生成链接器配置。它在早期启动序列中被 init 调用，并生成 `/linkerconfig/ld.config.txt`。

来自 `system/linkerconfig/main.cc`（第 33-43 行）：

```cpp
int main(int argc, char** argv) {
  // ...
  auto config = linkerconfig::GenerateConfiguration(
      linkerconfig::GetPlatformVndkVersion(),
      linkerconfig::Modules::GetInstance());
  // Write ld.config.txt to /linkerconfig/
  linkerconfig::GenerateLinkerConfig(config);
}
```

该工具使用模块化的构建器模式。每个命名空间在 `system/linkerconfig/contents/namespace/` 中都有一个专用的构建器：

| 构建器文件 | 命名空间 | 用途 |
|-------------|-----------|---------|
| `systemdefault.cc` | `default`（系统） | 框架代码 |
| `vendordefault.cc` | `default`（供应商） | 供应商二进制文件 |
| `vndk.cc` | `vndk` / `vndk_product` | VNDK 库 |
| `sphal.cc` | `sphal` | 同进程 HAL（Same-process HAL） |
| `rs.cc` | `rs` | RenderScript |
| `apexdefault.cc` | APEX 特定 | 每个 APEX 的命名空间 |
| `productdefault.cc` | `default`（产品） | 产品分区 |
| `recoverydefault.cc` | `default`（恢复） | 恢复模式 |
| `isolateddefault.cc` | `default`（隔离） | 隔离进程 |

### 7.4.7 Bionic 库链接

每个命名空间都需要访问核心 Bionic 库。这由 `AddStandardSystemLinks` 函数配置：

来自 `system/linkerconfig/contents/common/system_links.cc`（第 29-62 行）：

```cpp
void AddStandardSystemLinks(Context& ctx) {
  auto& system = ctx.GetSystemNamespace();
  for (auto& ns : ctx.GetNamespaces()) {
    if (&ns == &system) continue;
    ns.AddLink(system.GetName(), new SystemLinkConfig(
        /* shared_libs = */ {},
        /* allow_all_shared_libs = */ true));
  }
}
```

这确保每个命名空间都可以通过指向系统命名空间的链接来解析 Bionic 的核心库。没有它，基本的 C 库函数将不可用。

### 7.4.8 系统命名空间配置

框架代码的系统（默认）命名空间在 `system/linkerconfig/contents/namespace/systemdefault.cc` 中配置。

来自 `system/linkerconfig/contents/namespace/systemdefault.cc`（第 31-77 行）：

```cpp
bool SystemDefault::Build() {
  // ...
  // System namespace is not isolated
  context_.SetSystemNamespaceIsolated(false);
  // ...
  AddStandardSystemLinks(context_);
  // ...
  // Explicitly exclude VNDK directories
  // Do not allow loading VNDK libraries from /system
  context_.SetSystemNamespaceExcludePath("/system/${LIB}/vndk");
  context_.SetSystemNamespaceExcludePath("/system/${LIB}/vndk-sp");
}
```

注意关于 VNDK 隔离的明确注释：

> **Do not allow loading VNDK libraries from /system**

这就是安全边界在行动：尽管系统命名空间拥有广泛的权限，但它特意排除了 VNDK 目录，以防止版本混合。

### 7.4.9 供应商命名空间配置

供应商进程在自己的命名空间中运行，具有严格的隔离：

来自 `system/linkerconfig/contents/namespace/vendordefault.cc`（第 35-68 行）：

```cpp
bool VendorDefault::Build() {
  // ...
  context_.SetVendorNamespaceIsolated(true);
  context_.AddVendorDefaultSearchPath("/odm/${LIB}");
  context_.AddVendorDefaultSearchPath("/vendor/${LIB}");
  // ...
  context_.AddVendorNamespaceLink("system",
                                  llndk_libs, /* allow_all = */ false);
  context_.AddVendorNamespaceLink("vndk",
                                  vndk_core_libs, /* allow_all = */ false);
  context_.AddVendorNamespaceLink("rs",
                                  {"libRS_internal.so"}, false);
}
```

供应商命名空间：

- 是 **隔离的**（`is_isolated=true`）——只能从列出的路径加载
- 可以搜索 `/odm/${LIB}` 和 `/vendor/${LIB}`（以及 hw/egl 子目录）
- 具有指向以下命名空间的链接：
  - **系统** 命名空间，用于 LL-NDK 库（libc、libm、libdl、liblog）
  - **VNDK** 命名空间，用于版本化的 VNDK 库
  - **RenderScript** 命名空间，用于 `libRS_internal.so`

### 7.4.10 VNDK 命名空间配置

VNDK 命名空间是版本化的 VNDK 库所在的位置：

来自 `system/linkerconfig/contents/namespace/vndk.cc`（第 30-123 行）：

```cpp
bool Vndk::Build() {
  // ...
  // Search order: extensions first, then APEX, then fallback
  context_.AddVndkSearchPath("/vendor/${LIB}/vndk-sp");
  context_.AddVndkSearchPath("/apex/com.android.vndk.v" +
                             version + "/${LIB}");
  context_.AddVndkSearchPath("/vendor/${LIB}");
  // ...
}
```

VNDK 命名空间的搜索顺序揭示了扩展机制：

1. **VNDK 扩展**（`/vendor/${LIB}/vndk-sp`）——供应商提供的 VNDK 库的替换或扩展
2. **VNDK APEX**（`/apex/com.android.vndk.vXX/${LIB}`）——作为 APEX 模块提供的规范 VNDK 库
3. **回退**——供应商自己的库目录，用于 VNDK 扩展所依赖的库

`vndk_product` 变体是为产品分区应用设计的并行命名空间，它可能使用与供应商代码不同的 VNDK 版本。

### 7.4.11 豁免列表：向后兼容性

链接器包含一个向后兼容的豁免列表：

来自 `bionic/linker/linker.cpp`（第 226-268 行）：

```cpp
static constexpr const char* kPlatformLibs[] = {
  "libandroid.so",
  "libcamera2ndk.so",
  "libdl.so",
  "libGLESv1_CM.so",
  "libEGL.so",
  // ...
};

static bool is_exempted(const char* name, uint32_t target_sdk_version) {
  if (target_sdk_version <= 23) {
    // Allow all platform libraries for Marshmallow and below
    for (const auto& lib : kPlatformLibs) {
      if (strcmp(name, lib) == 0) return true;
    }
  }
  return false;
}
```

目标 API 级别（targetSdkVersion）为 23（Marshmallow）或更低的应用可以直接访问这些平台库，即使它们不是 NDK 的一部分。这是必要的，因为许多 Treble 之前的应用都依赖于这些私有库。目标 API 级别为 24（Nougat）或更高的应用则受到严格的命名空间隔离。

### 7.4.12 命名空间如何与 dlopen 交互

当应用程序调用 `dlopen("libfoo.so", RTLD_NOW)` 时，将执行以下命名空间感知逻辑：

1. 链接器通过返回地址确定调用者的命名空间
2. 搜索调用者命名空间的路径
3. 如果未找到，则检查链接的命名空间，但仅限于链接的 shared_lib_sonames 集合中的库
4. 如果库位于隔离的命名空间中，链接器将验证它是否位于可访问的路径上

可访问性检查：

来自 `bionic/linker/linker.cpp`（第 1221-1249 行）：

```cpp
bool is_accessible(const char* filename) {
  // ...
  struct stat s;
  if (TEMP_FAILURE_RETRY(lstat(filename, &s)) == -1) {
    return false;
  }
  // Allow tmpfs (for JIT-compiled code)
  if (s.st_dev != static_cast<dev_t>(TMPFS_MAGIC)) {
    // Check against permitted paths
    // ...
  }
  return true;
}
```

注意 `TMPFS_MAGIC` 例外：从 tmpfs 加载的库（通过 `memfd_create()` 创建）绕过了可访问性检查。这使得应用可以在运行时创建库（例如 JIT 编译），而无需在库搜索路径上有一个可写的目录。

### 7.4.13 运行时命名空间创建

应用程序和框架可以通过 `android_create_namespace` API 在运行时创建新的命名空间：

来自 `bionic/linker/dlfcn.cpp`（第 51-57 行）：

```cpp
android_namespace_t* android_create_namespace(
    const char* name,
    const char* ld_library_path,
    const char* default_library_path,
    uint64_t type,
    const char* permitted_when_isolated_path,
    android_namespace_t* parent_namespace,
    const void* caller_addr) {
  // ...
}
```

这由 `libnativeloader` 使用，它为每个应用创建具有适当隔离的命名空间。每个应用都有自己的命名空间，可以看到：

- 应用自己的原生库（来自 APK）
- LL-NDK 库（通过指向系统命名空间的链接）
- VNDK 库（如果应用使用 NDK）
- 应用清单文件 `uses-native-library` 条目中列出的库

### 7.4.14 默认库路径

链接器根据设备配置定义默认的库搜索路径：

来自 `bionic/linker/linker.cpp`（第 105-154 行）：

```cpp
static constexpr const char* kDefaultLdPaths[] = {
  "/system/${LIB}",
  "/odm/${LIB}",
  "/vendor/${LIB}",
  nullptr
};

static constexpr const char* kAsanDefaultLdPaths[] = {
  "/data/asan/system/${LIB}",
  "/system/${LIB}",
  "/data/asan/odm/${LIB}",
  "/odm/${LIB}",
  "/data/asan/vendor/${LIB}",
  "/vendor/${LIB}",
  nullptr
};

static constexpr const char* kHwasanDefaultLdPaths[] = {
  "/system/${LIB}/hwasan",
  "/system/${LIB}",
  "/odm/${LIB}/hwasan",
  "/odm/${LIB}",
  "/vendor/${LIB}/hwasan",
  "/vendor/${LIB}",
  nullptr
};
```

有三组路径：

1. **默认（Default）** —— 正常操作：`/system/lib64`、`/odm/lib64`、`/vendor/lib64`
2. **ASan** —— 启用地址消毒器（AddressSanitizer）模式：首先搜索 `/data/asan/` 中的 ASan 插桩库，如果找不到则回退到正常路径
3. **HWASan** —— 硬件地址消毒器（Hardware AddressSanitizer）模式（仅限 AArch64）：首先搜索 `hwasan/` 子目录中的 HWASan 插桩库

这使得消毒构建能够与生产构建在同一设备上共存，当启用消毒器时消毒版本优先。

### 7.4.15 实践中的命名空间隔离

以下是一个具体例子，展示了命名空间隔离在 Treble 兼容设备上对于供应商进程的工作方式：

```mermaid
sequenceDiagram
    participant camera_server as camera_server
    participant vendor_ns as vendor/default
    participant vndk_ns as vndk
    participant system_ns as system/default

    camera_server->>vendor_ns: dlopen("libcamera_hal.so")
    vendor_ns->>vendor_ns: found in /vendor/lib64

    camera_server->>vendor_ns: DT_NEEDED libcutils.so
    vendor_ns->>vndk_ns: link (shared_libs includes libcutils.so)
    vndk_ns->>vndk_ns: found in /apex/com.android.vndk.v32/lib64

    camera_server->>vendor_ns: DT_NEEDED libc.so
    vendor_ns->>system_ns: link (LL-NDK)
    system_ns->>system_ns: found in /system/lib64

    camera_server->>vendor_ns: DT_NEEDED libandroid_runtime.so
    vendor_ns--xvendor_ns: BLOCKED (not in any link)
```

在这个场景中：

- `camera_server` 位于 vendor/default 命名空间
- 它可以加载自己的供应商库（`libcamera_hal.so`、`libqcom_camera.so`）
- 这些库可以通过 vndk 命名空间链接使用 VNDK 库（`libcutils.so`、`libutils.so`）
- 大家都可以通过指向系统命名空间的链接使用 LL-NDK 库（`libc.so`、`libm.so`、`liblog.so`）
- 对平台私有库（`libandroid_runtime.so`）的直接访问被命名空间隔离 **阻止**

### 7.4.16 VNDK 弃用与演进

VNDK 系统正在演進。最近的 AOSP 版本中，linkerconfig 包含了一个 `--deprecate_vndk` 标志：

来自 `system/linkerconfig/main.cc`（第 62-63 行）：

```cpp
DEFINE_bool(deprecate_vndk, false,
            "Generate configuration for deprecating VNDK");
```

趋势是使用 APEX 模块进行库版本控制，而不是 VNDK 机制。每个 APEX 可以携带自己的库版本，在自己的挂载命名空间和链接器命名空间中隔离。这提供了比 VNDK（共享同一个进程地址空间）更强的隔离性，并且更好地支持独立更新。

然而，VNDK 对于现有供应商实现的向后兼容性仍然至关重要，并且可能会在多个 Android 世代中与基于 APEX 的解决方案共存。

### 7.4.17 综合：库加载决策树

当链接器遇到 `DT_NEEDED` 条目或 `dlopen` 调用时，完整的决策过程如下：

```mermaid
graph TD
    A{Load library request} --> B{Determine caller namespace}
    B --> C{Search caller namespace paths}
    C --> D{Found?}
    D -->|Yes| E{Already loaded?}
    E -->|Yes| F[Return existing handle]
    E -->|No| G[Load and link]
    D -->|No| H{Check linked namespaces}
    H --> I{Found in linked ns?}
    I -->|Yes| J{Is library in shared list?}
    J -->|Yes| K{Accessible?}
    K -->|Yes| E
    K -->|No| L[Error: not accessible]
    J -->|No| L
    I -->|No| L
```

### 7.4.18 段加载详解

ElfReader 类中的 `LoadSegments()` 方法遍历每个 PT_LOAD 程序头，并将相应的文件区域映射到预留的地址空间中。

来自 `bionic/linker/linker_phdr.cpp`（第 987-1086 行）：

```cpp
bool ElfReader::LoadSegments() {
  for (const ElfW(Phdr)& phdr : phdr_table_) {
    if (phdr.p_type != PT_LOAD) continue;

    // 1. MapSegment
    if (!MapSegment(phdr, ...)) return false;

    // 2. ZeroFillSegment
    if (!ZeroFillSegment(phdr, ...)) return false;

    // 3. DropPaddingPages (for page size migration)
    if (!DropPaddingPages(phdr, ...)) return false;

    // 4. MapBssSection
    if (!MapBssSection(phdr, ...)) return false;
  }
  return true;
}
```

每个 PT_LOAD 段经过四个子操作：

1. **MapSegment / CompatMapSegment** —— 使用 `mmap64()` 和 `MAP_FIXED` 将文件内容映射到地址空间中。对于 16KiB 兼容模式，兼容路径将数据读入现有的匿名映射，而不是直接使用 `mmap`。

2. **ZeroFillSegment** —— 如果段是可写的，且其文件大小小于页面边界，则部分页面的剩余部分必须清零。这是 ELF 规范对 BSS 类数据的要求。

3. **DropPaddingPages** —— 当启用段扩展（用于页面大小迁移）时，使用 `MADV_DONTNEED` 释放段之间的填充页面，以减少内存压力。

4. **MapBssSection** —— 如果 `p_memsz > p_filesz`，超出的部分代表 BSS 数据。链接器在段的末尾映射额外的匿名页面，并使用 `prctl(PR_SET_VMA)` 将它们命名为 `.bss`。

**MapSegment 详解：**

来自 `bionic/linker/linker_phdr.cpp`（第 868-893 行）：

```cpp
bool ElfReader::MapSegment(const ElfW(Phdr)& phdr, ...) {
  // ...
  void* seg_addr = mmap64(load_bias_ + phdr.p_vaddr,
                          file_length, prot, MAP_FIXED | MAP_PRIVATE,
                          fd_, file_offset);
  // ...
  if ((phdr.p_flags & PF_X) && (phdr.p_align % kPmdSize == 0)) {
    madvise(seg_addr, file_length, MADV_HUGEPAGE);
  }
  // ...
}
```

注意透明大页支持：与 PMD 大小（2MB）对齐的可执行段将接收 `MADV_HUGEPAGE`，这会通知内核对这些映射使用大页。这减少了大型代码段的 TLB 缺失。

**拒绝 W+E 段：**

链接器拒绝那些同时可写且可执行（`W+E`）的段，从 API 级别 26 开始。这是一项安全措施：`W+E` 段将允许能够写入内存的攻击者也可以执行该内存，从而破坏 W^X 保护。

**用于页面大小迁移的段扩展：**

`_extend_load_segment_vma` 函数扩展段文件后端的部分，以填充相邻 PT_LOAD 段之间的间隙。这是必要的，因为在系统页面大小大于 ELF 构建时的页面大小的系统上，段之间的间隙会映射为单独的 VMA（虚拟内存区域），消耗内核 slab 内存。通过将段扩展为连续的，内核可以将它们合并成一个 VMA：

来自 `bionic/linker/linker_phdr.cpp`（第 817-866 行）：

```cpp
static bool _extend_load_segment_vma(ElfReader& reader, ...) {
  // ...
  void* start = reader.load_bias_ + prev_phdr.p_vaddr +
                prev_phdr.p_memsz;
  size_t length = next_phdr.p_vaddr - (prev_phdr.p_vaddr +
                 prev_phdr.p_memsz);
  // Extend previous load segment to fill gap
  mmap64(start, length, PROT_NONE,
         MAP_FIXED | MAP_ANONYMOUS | MAP_PRIVATE, -1, 0);
  // ...
}
```

### 7.4.19 find_libraries 算法

`find_libraries` 函数是依赖解析的主力。它实现了一个多阶段算法，处理循环依赖、跨命名空间加载以及为 ASLR 进行的加载洗牌。

来自 `bionic/linker/linker.cpp`（第 1459-1528 行）：

```cpp
bool find_libraries(android_namespace_t* ns,
                    TaskVector& load_tasks,
                    // ...
                    ) {
  // Phase 1: gather all DT_NEEDED libraries
  // Creates LoadTask entries for each dependency
  // Phase 2: resolve across namespaces
  // For libraries not found in the caller ns, check links
  // Phase 3: handle circular dependencies
  // Detect and break cycles using load groups
  // Phase 4: shuffle if aslr_libraries is true
  // Randomize load order before actual loading
}
```

四个阶段代表了一个精心排序的回退链：

```mermaid
graph LR
    P1[Phase 1: 收集依赖] --> P2[Phase 2: 跨命名空间解析]
    P2 --> P3[Phase 3: 处理循环依赖]
    P3 --> P4[Phase 4: 洗牌以实现 ASLR]
    P4 --> LOAD[执行加载]
```

**为 ASLR 加载洗牌：**

在所有 LoadTask 创建之后但加载之前，链接器会打乱加载顺序：

来自 `bionic/linker/linker.cpp`（第 1532-1543 行）：

```cpp
if (aslr_libraries) {
  std::srand(/* seed */);
  std::random_shuffle(load_tasks.begin(), load_tasks.end());
}
```

这会随机化库映射到内存中的顺序，补充了来自 `ReserveWithAlignmentPadding` 的每个库的 ASLR。即使攻击者知道进程加载了哪些库，顺序也是不可预测的。

### 7.4.20 重复检测与 Soname 契约

链接器使用两种策略来检测库是否已经加载：

**通过 inode（最强）：**

来自 `bionic/linker/linker.cpp`（第 1106-1137 行）：

```cpp
soinfo* find_loaded_library_by_inode(
    android_namespace_t* ns, const char* name,
    const struct stat& file_stat) {
  // Compare dev_t and ino_t
  for (soinfo* si : ns->soinfo_list_) {
    if (si->get_st_dev() == file_stat.st_dev &&
        si->get_st_ino() == file_stat.st_ino) {
      return si;
    }
  }
  return nullptr;
}
```

**通过 realpath（回退）：**

```cpp
soinfo* find_loaded_library_by_realpath(
    android_namespace_t* ns, const char* realpath) {
  for (soinfo* si : ns->soinfo_list_) {
    if (strcmp(si->get_realpath(), realpath) == 0) {
      return si;
    }
  }
  return nullptr;
}
```

基于 inode 的检查正确处理了符号链接和硬链接：如果 `/system/lib64/libfoo.so` 和 `/system/lib64/libfoo_v2.so` 是指向同一文件的硬链接，inode 检测可确保只加载一个副本。realpath 检查处理了 proc 未挂载的情况（早期启动）。

### 7.4.21 DT_NEEDED 处理与 DT_RUNPATH

当首次加载一个库时，链接器会扫描其 `.dynamic` 部分以查找 DT_NEEDED 条目（它所依赖的库）和 DT_RUNPATH（额外的搜索路径）：

来自 `bionic/linker/linker.cpp`（第 1276-1310 行）：

```cpp
bool soinfo::prelink_image() {
  // ...
  for (const ElfW(Dyn)& d : dynamic_) {
    if (d.d_tag == DT_NEEDED) {
      // Record dependency soname
      add_dt_needed(strtab + d.d_un.d_val);
    } else if (d.d_tag == DT_RUNPATH) {
      // Add to library search path
      set_dt_runpath(strtab + d.d_un.d_val);
    } else if (d.d_tag == DT_FLAGS_1) {
      if (d.d_un.d_val & DF_1_GLOBAL) {
        set_dt_flags_1(d.d_un.d_val);
      }
    }
  }
  // ...
}
```

DT_FLAGS_1 被提前检查，因为 `DF_1_GLOBAL` 标志决定了该库是否应该在全局作用域中可见。这必须在加载其依赖项之前知道，以便命名空间链接正确。

`fix_dt_needed` 函数处理了一个向后兼容问题：一些较旧的 32 位库的 DT_NEEDED 条目中含有绝对路径，而不是裸 soname。对于目标 API 级别 22 或更低的应用，该函数会去除目录部分。

### 7.4.22 GDB 集成

链接器维护一个调试数据结构，GDB 用它来发现已加载的库。这就是 `link_map` 结构，是标准 ELF 调试接口的一部分。

来自 `bionic/linker/linker_main.cpp`（第 207-215 行）：

```cpp
// Global r_debug structure for GDB
static r_debug _r_debug;

// Updated whenever a library is loaded/unloaded
void soinfo::notify_gdb_of_load() const {
  _r_debug.r_state = r_debug::RT_ADD;
  _r_debug.r_brk(); // Breakpoint for GDB
  _r_debug.r_state = r_debug::RT_CONSISTENT;
}
```

每个 `soinfo` 都包含一个 `link_map_head`，构成双向链表的一部分。GDB 通过 `r_debug` 结构（在链接器的符号表中暴露为 `_r_debug`）读取此列表，以枚举已加载的库，在新加载的代码中设置断点，并解析符号地址。

当加载或卸载库时，链接器调用 `notify_gdb_of_load` 或 `notify_gdb_of_unload`，这些函数会更新 `r_debug` 状态并触发一个 GDB 可以捕获的断点：

来自 `bionic/linker/linker.cpp`（第 274-295 行）：

```cpp
void soinfo::notify_gdb_of_load() const {
  // ...
  r_debug* rd = get_r_debug();
  rd->r_state = r_debug::RT_ADD;
  rd->r_brk();
  rd->r_state = r_debug::RT_CONSISTENT;
}

void soinfo::notify_gdb_of_unload() const {
  r_debug* rd = get_r_debug();
  rd->r_state = r_debug::RT_DELETE;
  rd->r_brk();
  rd->r_state = r_debug::RT_CONSISTENT;
}
```

### 7.4.23 CFI（控制流完整性）影子

链接器维护一个 CFI 影子——一种数据结构，使 LLVM 的控制流完整性检查能够在运行时生效：

来自 `bionic/linker/linker.cpp`（第 173-177 行）：

```cpp
static struct {
  uintptr_t shadow_base;
  size_t shadow_size;
} cfi_shadow;

// After all libraries are loaded
void initialize_cfi_shadow() {
  // ...
}
```

所有库加载并链接完成后，链接器初始化 CFI 影子：

来自 `bionic/linker/linker_main.cpp`（第 503 行）：

```cpp
if (g_cfi_enabled) initialize_cfi_shadow();
```

CFI 影子将每个可执行页面映射到一个影子条目，该条目记录了哪些间接调用目标是有效的。当 CFI 插桩的库进行间接调用时，它会检查影子以验证目标是否为有效的函数入口点。无效目标会通过 `__loader_cfi_fail` 触发受控崩溃。

### 7.4.24 链接器中的 TLS（线程局部存储）

链接器为所有加载的库管理 ELF TLS（线程局部存储）。在 C/C++ 中使用 `__thread` 或 `thread_local` 声明的 TLS 变量需要按线程分配副本，链接器负责分配和初始化这些副本。

来自 `bionic/linker/linker_tls.h`（第 36-65 行）：

```cpp
struct TlsModule {
  size_t offset;        // Static TLS offset
  size_t size;          // Size of the TLS block
  const void* image;    // Initialization image
  // ...
};

struct TlsDescriptor {
  size_t generation;
  union {
    TlsResolvers resolver;
    size_t static_offset;
  };
};
```

有两种 TLS 分配策略：

1. **静态 TLS** —— 用于可执行文件和启动时加载的库。在任何线程创建之前计算静态 TLS 总大小，并且每个线程的 TLS 块作为线程栈的一部分预分配。

2. **动态 TLS** —— 用于通过 `dlopen()` 在线程存在后加载的库。这些库使用动态线程向量（DTV），当线程首次访问来自 dlopen 库的 TLS 时，该向量会被延迟扩展。

三个 TLSDESC 解析器处理不同情况：

- `tlsdesc_resolver_static` —— 静态 TLS 的快速路径（单次偏移相加）
- `tlsdesc_resolver_dynamic` —— 动态 TLS 的慢速路径（可能需要分配）
- `tlsdesc_resolver_unresolved_weak` —— 对于解析为 null 的弱 TLS 符号（返回一个虚拟地址）

### 7.4.25 MTE 全局变量支持

在具有 MTE（内存标记扩展）的 AArch64 硬件上，链接器可以标记已加载库中的全局变量：

来自 `bionic/linker/linker_soinfo.h`（第 70 行）：

```cpp
bool has_mte_globals() const;
```

`apply_memtag_if_mte_globals` 方法（在重定位期间使用）检查重定位目标地址是否落在已标记的全局区域中，并应用相应的标记。这可以在运行时捕获全局变量上的缓冲区溢出。

来自 `bionic/linker/linker_relocate.cpp`（第 169 行）：

```cpp
if (has_mte_globals_) apply_memtag_if_mte_globals(addr);
```

### 7.4.26 调试链接器

链接器提供了多种调试机制：

**LD_DEBUG 环境变量：**

设置 `LD_DEBUG` 会启用详细日志记录。该值是一个逗号分隔的类别列表：

| 值 | 记录内容 |
|-------|-------------|
| `any` | 所有调试输出 |
| `lookup` | 符号查找结果 |
| `reloc` | 重定位处理 |
| `timing` | 总链接时间（微秒） |
| `statistics` | 重定位计数（绝对、相对、符号、缓存） |

**LD_SHOW_AUXV：**

设置此环境变量会在启动时转储辅助向量，显示 AT_PHDR、AT_ENTRY、AT_BASE、AT_HWCAP 等。

**链接器日志记录：**

来自 `bionic/linker/linker_main.cpp`（第 508-513 行）：

```cpp
if (getenv("LD_DEBUG") != nullptr) {
  g_ld_debug_verbosity = parse_ld_debug(getenv("LD_DEBUG"));
  // ...
}
if (getenv("LD_SHOW_AUXV") != nullptr) {
  dump_auxv();
}
```

注意，`LD_DEBUG` 和 `LD_SHOW_AUXV` 仅在未设置 `AT_SECURE` 时（即对于非 setuid/non-setgid 进程）才被接受。这可以防止特权进程的信息泄漏。

### 7.4.27 ldd 工具

Android 的链接器包含一个内置的 `ldd` 等效工具。当以 `linker64 --list /path/to/binary` 方式调用时，链接器会设置 `g_is_ldd` 标志：

来自 `bionic/linker/linker_main.cpp`（第 489-492 行）：

```cpp
if (argc >= 3 && strcmp(argv[1], "--list") == 0) {
  g_is_ldd = true;
  // ...
}
```

在 ldd 模式下，链接器加载所有依赖项（同时打印它们的路径），但在调用构造函数之前退出。这可以安全地揭示依赖树，而无需执行任何库代码。

### 7.4.28 链接器命名空间生命周期

命名空间在进程启动期间和运行时具有定义的生命周期：

```mermaid
stateDiagram-v2
    [*] --> ConfigLoaded: 读取 ld.config.txt
    ConfigLoaded --> NamespacesCreated: init_default_namespaces()
    NamespacesCreated --> Active: 系统/vndk/供应商命名空间活动

    state Active {
        [*] --> RuntimeCreate: android_create_namespace()
        RuntimeCreate --> AppNamespace: 为每个应用命名空间
        AppNamespace --> RuntimeCreate: 更多应用启动
    }

    AppNamespace --> [*]: 进程退出
```
## 7.5 Musl：宿主机端的 Bionic 替代方案

虽然 Bionic 是 Android 面向设备目标的 C 库，但 AOSP 也集成了 **musl libc** 作为**宿主机工具编译**的替代 C 库。本节将解释 musl 为何存在于 AOSP、它如何集成以及何时用它替代 glibc。

### 7.5.1 为何 AOSP 中引入 Musl？

Android 的构建系统运行在 Linux 宿主机上。默认情况下，宿主机工具（如 `aapt2`、`dex2oat` 或 `zipalign`）会针对大多数 Linux 发行版的标准 C 库 **glibc** 进行编译。然而，glibc 在构建工具分发方面存在一些缺点：

- **动态链接依赖** — glibc 二进制文件依赖于宿主机上精确的 glibc 版本，在较旧的系统上会导致 “GLIBC_2.XX 未找到” 错误
- **共享库体积大** — glibc 会引入许多共享对象
- **复杂的静态链接** — glibc 不鼓励静态链接，且在静态链接时存在已知问题（NSS、locale、dlopen）

Musl 解决了这些问题：

- **简洁的静态链接** — musl 从一开始就被设计为支持静态链接
- **最小的依赖** — 生成自包含的二进制文件
- **可移植输出** — 静态链接的 musl 二进制文件可在任何 Linux 内核版本上运行，无需担心 glibc 版本

### 7.5.2 Musl 源代码与版本

Musl 位于 AOSP 源码树中的 `external/musl/`：

```
external/musl/
├── Android.bp
├── include/          # musl 头文件
├── src/              # musl 源代码
├── arch/             # 架构特定代码
└── android/          # Android 特定适配
```

`android/` 目录包含针对 Android 的特定适配，以弥合 musl 上游行为与 AOSP 需求之间的差异。

### 7.5.3 为宿主机构建启用 Musl

通过环境变量 `USE_HOST_MUSL` 来激活 musl：

```bash
export USE_HOST_MUSL=true
m host_tools
```

构建系统的适配流程经过以下层次：

```mermaid
graph TD
    A[USE_HOST_MUSL=true] --> B[Soong 读取环境变量]
    B --> C{选择工具链工厂}
    C -->|USE_HOST_MUSL=true| D[MuslToolchainFactory]
    C -->|false (默认)| E[GlibcToolchainFactory]
    D --> F[使用 --sysroot /dev/null]
    F --> G[编译静态 musl 二进制文件]
    E --> H[标准 glibc 动态链接]
```

```
# 内部：在 build/soong/cc/config/global.go 中检查变量
if envTrue("USE_HOST_MUSL") {
    return &linuxMuslToolchainFactory{}
}
```

### 7.5.4 构建系统集成

启用 musl 后，Soong 会选择专用的工具链工厂，覆盖默认的基于 glibc 的宿主机编译：

```go
// build/soong/cc/config/global.go
func linuxMuslBegin(ctx BaseContext) {
    ctx.Static()  // 强制静态链接
    ctx.CFlags = append(ctx.CFlags, "--sysroot /dev/null")
}
```

```go
// 工具链工厂选择
var hostToolchainFactory linuxToolchainFactory = &glibcHostFactory{}
if useMusl {
    hostToolchainFactory = &muslHostFactory{}
}
```

`--sysroot /dev/null` 标志至关重要：它防止编译器查找任何系统头文件或库，确保与宿主机的 glibc 完全隔离。所有头文件都来自 musl 自身的 `include/` 目录。

#### 架构支持

Musl 支持四种宿主机架构，每种架构都有专用的 LLVM 三元组：

| 架构 | LLVM 三元组 | 工具链工厂 |
|---|---|---|
| x86 | `i686-linux-musl` | `linuxMuslX86ToolchainFactory` |
| x86_64 | `x86_64-linux-musl` | `linuxMuslX8664ToolchainFactory` |
| ARM | `arm-linux-musleabihf` | `linuxMuslArmToolchainFactory` |
| ARM64 | `aarch64-linux-musl` | `linuxMuslArm64ToolchainFactory` |

#### CRT 目标文件

Musl 提供自己的 C 运行时启动目标文件，在 `Android.bp` 中定义：

```json
cc_prebuilt_library_shared {
    name: "libc_musl_crt",
    srcs: ["crt1.o", "crti.o", "crtn.o"],
    export_include_dirs: ["include"],
}
```

#### 默认共享库

```json
cc_prebuilt_library_shared {
    name: "libc_musl",
    srcs: ["libc.a"],  // musl 的静态库归档文件
    export_include_dirs: ["include"],
}
```

当 musl 激活时，`libc_musl` 会取代 glibc 成为默认的系统共享库。所有宿主机工具都会链接到它。

### 7.5.5 预构建的 Musl 工具链

预构建的 Clang 工具链包含了所有受支持架构的 musl 运行时库：

```
prebuilts/clang/host/linux-x86/clang-<version>/
├── lib/i386-linux-musl/        # 32 位 x86 musl 运行时
├── lib/x86_64-linux-musl/      # 64 位 x86 musl 运行时
├── lib/arm-linux-musleabihf/   # ARM musl 运行时
└── lib/aarch64-linux-musl/     # ARM64 musl 运行时
```

### 7.5.6 Bionic 与 Musl 的头文件共享

有趣的是，musl 复用了 Bionic 内核 UAPI 层的部分头文件。构建系统会生成一个包含 Bionic 内核头文件的 musl sysroot：

```bash
cp bionic/libc/kernel/uapi/linux/*.h \
   external/musl/sysroot/linux/
```

这确保了 musl 和 Bionic 在内核结构体定义（`ioctl` 编号、套接字选项等）上保持一致，因为两者最终都面向同一个 Linux 内核。

### 7.5.7 Musl 的 Sanitizer 限制

并非所有 sanitizer 都能与 musl 配合使用。构建系统会禁用其中几个：

```make
my_sanitize := ""
ifeq ($(HOST_OS),linux)
ifeq ($(USE_HOST_MUSL),true)
    # musl 不支持 UBSan 和 TSAN
    my_sanitize := never
endif
endif
```

Sanitizer 运行时与 musl 是静态链接的（不像 glibc 中可动态加载），因为 musl 的动态链接器对 `LD_PRELOAD` 和 `dlopen` 有着不同的语义。

### 7.5.8 Bionic vs. Musl vs. Glibc

#### AOSP 三种 C 库的对比

```mermaid
graph LR
    subgraph 设备
        B[Bionic]
    end
    subgraph 宿主机
        G[glibc（默认）]
        M[musl（USE_HOST_MUSL=true）]
    end
    B -->|专为 Android| 内核
    G -->|通用 Linux| 发行版
    M -->|静态可移植| 任意 Linux
```

| 方面 | Bionic | glibc | musl |
|---|---|---|---|
| **目标** | Android 设备 | Linux 宿主机（默认） | Linux 宿主机（可选择） |
| **静态链接** | 支持 | 有问题（NSS/locale） | 简洁、推荐 |
| **二进制可移植性** | 不适用（仅设备） | 与宿主机 glibc 版本绑定 | 可在任何 Linux 上运行 |
| **大小** | 最小 | 大 | 最小 |
| **POSIX 合规性** | 部分（刻意设计） | 完全 | 近乎完全 |
| **线程模型** | pthread（自定义） | NPTL | 自定义轻量级 |
| **激活方式** | 设备默认 | 宿主机默认 | `USE_HOST_MUSL=true` |

### 7.5.9 何时使用 Musl

Musl 主要适用于：

- **CI/CD 环境** — glibc 版本不一的构建服务器
- **封闭式构建** — 独立于宿主机系统库的可重现构建
- **分发** — 发布可在不同 Linux 发行版上运行的预构建宿主机工具
- **交叉编译** — 为 ARM 构建服务器构建宿主机工具（ARM64 musl 工具链）

AOSP 构建基础设施正逐步转向使用 musl 来编译宿主机工具，以提高构建的封闭性，减少“在我的机器上能跑”的问题。

---
## 7.6 高级话题

### 7.6.1 soinfo 方法接口

`soinfo` 结构体提供了丰富的方法接口，供链接器操作已加载的库。这些关键方法揭示了已加载库的生命周期：

来自 `bionic/linker/linker_soinfo.h`（第 250-347 行）：

```cpp
struct soinfo {
  // Lifecycle
  void call_constructors();
  void call_destructors();
  void call_pre_init_constructors();
  bool prelink_image(bool deterministic_memtag_globals = false);
  bool link_image(const SymbolLookupList& lookup_list,
                  soinfo* local_group_root,
                  const android_dlextinfo* extinfo,
                  size_t* relro_fd_offset);
  bool protect_relro();
  bool protect_16kib_app_compat_code();

  // MTE support
  void tag_globals(bool deterministic_memtag_globals);
  ElfW(Addr) apply_memtag_if_mte_globals(ElfW(Addr) sym_addr) const;

  // Symbol lookup
  const ElfW(Sym)* find_symbol_by_name(SymbolName& symbol_name,
                                        const version_info* vi) const;
  ElfW(Sym)* find_symbol_by_address(const void* addr);

  ElfW(Addr) resolve_symbol_address(const ElfW(Sym)* s) const {
    if (ELF_ST_TYPE(s->st_info) == STT_GNU_IFUNC) {
      return call_ifunc_resolver(s->st_value + load_bias);
    }
    return static_cast<ElfW(Addr)>(s->st_value + load_bias);
  }

  // Reference counting
  size_t increment_ref_count();
  size_t decrement_ref_count();
  size_t get_ref_count() const;

  // Navigation
  soinfo* get_local_group_root() const;
  soinfo_list_t& get_children();
  soinfo_list_t& get_parents();
  android_namespace_t* get_primary_namespace();
  android_namespace_list_t& get_secondary_namespaces();

  // Version support
  const ElfW(Versym)* get_versym(size_t n) const;
  ElfW(Addr) get_verneed_ptr() const;
  size_t get_verneed_cnt() const;
  ElfW(Addr) get_verdef_ptr() const;
  size_t get_verdef_cnt() const;
};
```

`resolve_symbol_address` 方法值得特别关注：对于标准符号，它只是将加载基址（load bias）加到符号值上。但对于 GNU IFUNC 符号（`STT_GNU_IFUNC`），它会调用 IFUNC 解析器函数，在运行时确定实际的实现地址。这是实现架构特定优化（如第 7.1.6 节中的 memcpy 变体）的派发方式。

生命周期方法按严格顺序调用：

```mermaid
graph TD
    A["soinfo_alloc()"] --> B["ElfReader::Read()"]
    B --> C["ElfReader::Load()"]
    C --> D["prelink_image()"]
    D --> E["link_image()"]
    E --> F["protect_relro()"]
    F --> G["call_pre_init_constructors()"]
    G --> H["call_constructors()"]

    H --> I["Library in use"]

    I --> J["call_destructors()"]
    J --> K["soinfo_free()"]

    style A fill:#e1f5fe
    style D fill:#fff3e0
    style E fill:#f3e5f5
    style H fill:#e8f5e9
    style I fill:#c8e6c9
    style K fill:#ffcdd2
```

**prelink_image()** 解析 `.dynamic` 节，填充 soinfo 的各个字段：符号表、字符串表、哈希表、重定位表以及 init/fini 数组。它不会解析任何符号。

**link_image()** 处理所有重定位，解析符号引用并修补代码和数据。此步骤之后，所有函数指针和全局变量引用都指向正确的地址。

**protect_relro()** 将 RELRO（Relocation Read-Only，只读重定位）页标记为只读。RELRO 是一项安全特性：在重定位应用到 GOT（Global Offset Table，全局偏移表）之后，这些内存页会被重新映射为只读，以防止 GOT 覆写攻击。

### 7.6.2 GNU 哈希：NEON 加速的符号查找

链接器为 ARM 架构提供了 NEON 加速的 GNU 哈希实现：

来自 `bionic/linker/linker_gnu_hash.h`（第 35-54 行）：

```cpp
#if defined(__arm__) || defined(__aarch64__)
#define USE_GNU_HASH_NEON 1
#else
#define USE_GNU_HASH_NEON 0
#endif

#if USE_GNU_HASH_NEON
#include "arch/arm_neon/linker_gnu_hash_neon.h"
#endif

static std::pair<uint32_t, uint32_t>
calculate_gnu_hash_simple(const char* name) {
  uint32_t h = 5381;
  const uint8_t* name_bytes =
      reinterpret_cast<const uint8_t*>(name);
  #pragma unroll 8
  while (*name_bytes != 0) {
    h += (h << 5) + *name_bytes++; // h*33 + c
  }
  return { h, reinterpret_cast<const char*>(name_bytes) - name };
}

static inline std::pair<uint32_t, uint32_t>
calculate_gnu_hash(const char* name) {
#if USE_GNU_HASH_NEON
  return calculate_gnu_hash_neon(name);
#else
  return calculate_gnu_hash_simple(name);
#endif
}
```

GNU 哈希函数（`h = h * 33 + c`，初始值为 5381）是著名的 DJB 哈希。简单实现使用 `#pragma unroll 8` 提示编译器展开循环。在 ARM 上，NEON 实现运用 SIMD 指令并行处理多个字节，对于较长的符号名，速度有可测量的提升。

该函数同时返回哈希值和符号名长度。长度是哈希计算过程中的副产品（我们会扫描到空终止符），从而避免了稍后在查找中进行冗余的 `strlen()` 调用。

### 7.6.3 CFI 影子架构

CFI（Control Flow Integrity，控制流完整性）影子是由链接器管理的一项关键安全特性。它提供了一个查找表，将代码地址映射到 CFI 验证信息。

来自 `bionic/linker/linker_cfi.h`（第 38-49 行）：

```cpp
// This class keeps the contents of CFI shadow up-to-date with the
// current set of loaded libraries.
// Shadow is mapped and initialized lazily as soon as the first
// CFI-enabled DSO is loaded. It is updated after any library is
// loaded (but before any constructors are ran), and before any
// library is unloaded.
class CFIShadowWriter : private CFIShadow {
  uint16_t* MemToShadow(uintptr_t x) {
    return reinterpret_cast<uint16_t*>(
        *shadow_start + MemToShadowOffset(x));
  }
```

该影子具有以下特点：

-   **延迟初始化** -- 在第一个启用了 CFI 的库被加载之前不会创建，避免了未使用 CFI 的进程产生开销。
-   **16 位粒度** -- 每个影子条目是一个 16 位值，编码了对应代码地址范围的验证信息。
-   **更新时机** -- 在库加载后（构造函数运行前）以及库卸载前进行更新。这确保了在构造函数执行期间，CFI 检查基于一致的影子数据。
-   **集成** -- 当 CFI 检查失败时，`dlfcn.cpp` 中的 `__loader_cfi_fail` 函数会被调用，它提供了一个带诊断信息的集中式崩溃处理程序。

### 7.6.4 块分配器

链接器使用自定义的块分配器来管理 soinfo 及相关结构体，而非使用 malloc。这带来了两个好处：

1.  **确定的布局** -- 所有 soinfo 结构体都位于已知的内存页中，使得通过 `ProtectedDataGuard` 进行写保护成为可能。
2.  **不依赖 malloc** -- 在 libc 加载之前的早期初始化阶段，链接器无法使用 malloc（其实现位于 libc.so 中）。

来自 `bionic/linker/linker.cpp`（第 89-91 行）：

```cpp
static LinkerTypeAllocator<soinfo> g_soinfo_allocator;
static LinkerTypeAllocator<LinkedListEntry<soinfo>> g_soinfo_links_allocator;
static LinkerTypeAllocator<android_namespace_t> g_namespace_allocator;
static LinkerTypeAllocator<LinkedListEntry<android_namespace_t>>
    g_namespace_list_allocator;
```

`LinkerTypeAllocator` 以页大小的内存块为单位分配对象。当需要新对象但当前块已满时，会通过 `mmap` 分配一个新页。该分配器追踪所有页面，使得 `protect_all()` 能够遍历这些页面并使用 `mprotect()` 更改它们的保护属性。

来自 `bionic/linker/linker.cpp`（第 484-491 行）：

```cpp
void ProtectedDataGuard::protect_data(int protection) {
  g_soinfo_allocator.protect_all(protection);
  g_soinfo_links_allocator.protect_all(protection);
  g_namespace_allocator.protect_all(protection);
  g_namespace_list_allocator.protect_all(protection);
}
```

这意味着在 `dlopen`/`dlclose` 调用之间，所有链接器元数据都是只读的。攻击者如果破坏了 soinfo 结构体（例如，试图重定向函数指针），就会在破坏行为被利用之前触发页错误（page fault）。

### 7.6.5 链接器中的 Sanitizer 支持

链接器与多种 Sanitizer 深度集成：

**ASan（AddressSanitizer，地址消毒器）：**

经过 ASan 插桩的库安装在 `/data/asan/system/lib64/`（以及 vendor/odm 的类似路径）下。当检测到 ASan 模式时，链接器会将这些路径添加到搜索路径的前端，确保插桩版本的库优先于生产版本。

**HWASan（Hardware AddressSanitizer，硬件地址消毒器）：**

经过 HWASan 插桩的库位于 `hwasan/` 子目录中。链接器通过弱回调函数向 HWASan 通知库的加载/卸载事件：

来自 `bionic/libc/bionic/libc_init_dynamic.cpp`（第 75-80 行）：

```cpp
extern "C" __attribute__((weak)) void __hwasan_library_loaded(
    ElfW(Addr) base,
    const ElfW(Phdr)* phdr,
    ElfW(Half) phnum);
extern "C" __attribute__((weak)) void __hwasan_library_unloaded(
    ElfW(Addr) base,
    const ElfW(Phdr)* phdr,
    ElfW(Half) phnum);
```

这些弱符号仅在 HWASan 运行时存在时才会被解析，这使得同一个链接器二进制文件可以在有或没有 HWASan 的环境下工作。

**MTE（Memory Tagging Extension，内存标记扩展）：**

MTE 支持在多个层面集成：

-   **栈标记** -- 在加载了所有通过 `.dynamic` 节请求栈标记的库之后，链接器会调用 `__libc_init_mte_stack()`。
-   **堆标记** -- 通过 ELF note（`note_memtag_heap_async.S` / `note_memtag_heap_sync.S`）启用。
-   **全局变量标记** -- 链接器的 `tag_globals()` 方法对选择启用的库中的全局变量应用 MTE 标记。

### 7.6.6 完整进程启动序列

结合本章中的所有组件，以下是动态链接的 Android 应用从 `exec()` 到 `main()` 的完整序列：

```mermaid
sequenceDiagram
    participant K as Kernel
    participant L as Linker
    participant LC as libc.so
    participant A as Application

    Note over K: exec() system call
    K->>K: Parse ELF headers
    K->>K: Map PT_LOAD segments
    K->>K: Read PT_INTERP -> /system/bin/linker64
    K->>K: Map linker into process
    K->>K: Set up auxiliary vector
    K->>K: Set up process stack
    K->>L: Transfer to linker _start

    Note over L: Phase 1: Self-bootstrap
    L->>L: __linker_init()
    L->>L: Self-relocate (no external deps)
    L->>L: Set up linker soinfo

    Note over L: Phase 2: Environment
    L->>L: Sanitize AT_SECURE env vars
    L->>L: __system_properties_init()
    L->>L: platform_properties_init() [BTI check]
    L->>L: linker_debuggerd_init()
    L->>L: Parse LD_DEBUG, LD_LIBRARY_PATH, LD_PRELOAD

    Note over L: Phase 3: Executable setup
    L->>L: get_executable_info() or load_executable()
    L->>L: Create somain soinfo
    L->>L: __libc_init_mte() [AArch64]
    L->>L: add_vdso() [link VDSO as vdso soinfo]
    L->>L: PIE validation (ET_DYN required)
    L->>L: init_default_namespaces()

    Note over L: Phase 4: Dependency resolution
    L->>L: somain->prelink_image()
    L->>L: Collect DT_NEEDED + LD_PRELOAD names
    L->>L: find_libraries() [BFS dependency walk]

    loop For each dependency
        L->>L: find_library_internal()
        L->>L: Search namespace paths
        L->>L: ElfReader::Read() + Load()
        L->>L: Create soinfo
        L->>L: Collect transitive DT_NEEDED
    end

    Note over L: Phase 5: Linking
    loop For each loaded library
        L->>L: prelink_image()
        L->>L: link_image() [relocations]
        L->>L: protect_relro()
    end

    Note over L: Phase 6: Stack tagging & TLS
    L->>L: __libc_init_mte_stack() [AArch64]
    L->>L: linker_finalize_static_tls()
    L->>L: __libc_init_main_thread_final()

    Note over L: Phase 7: CFI
    L->>L: CFIShadow::InitialLinkDone()

    Note over L: Phase 8: Initialization
    L->>LC: Call __libc_preinit() [.preinit_array]
    LC->>LC: Init TLS, globals, properties
    LC->>LC: Init Scudo allocator
    LC->>LC: Init netd client

    L->>L: somain->call_pre_init_constructors()

    loop For each library (dependency order)
        L->>L: si->call_constructors()
    end

    Note over L: Phase 9: Handoff
    L->>L: purge_unused_memory()
    L->>A: Jump to AT_ENTRY (executable entry point)
    A->>LC: __libc_init() -> main(argc, argv, envp)
```

这个序列诠释了为什么链接器是 Android 中对性能最为敏感的组件之一。在链接器中花费的每一微秒，都会因每个进程的启动而被倍乘。链接器的精心优化——符号缓存、模板特化的重定位循环、NEON 加速的哈希、保护数据守卫——都是为了尽可能降低这种启动开销。

### 7.6.7 错误消息与诊断

当链接失败时，链接器会提供详细的错误消息。理解这些消息对于调试原生库问题至关重要：

| 错误消息 | 原因 | 解决方案 |
| :--- | :--- | :--- |
| `"libfoo.so" not found` | 库不在任何搜索路径上 | 检查命名空间路径、APK lib 目录 |
| `cannot locate symbol "bar" referenced by "libfoo.so"` | 未解析的强符号 | 检查库依赖和符号可见性 |
| `"libfoo.so" is not accessible for the namespace "default"` | 命名空间隔离 | 检查 linkerconfig 和 uses-native-library 清单 |
| `"libfoo.so" is 32-bit instead of 64-bit` | ABI 不匹配 | 为正确的架构构建库 |
| `"libfoo.so" has bad ELF magic` | 损坏或非 ELF 文件 | 检查文件完整性 |
| `Android only supports position-independent executables` | 非 PIE 可执行文件 | 使用 -fPIE -pie 重新构建 |
| `has load segments that are both writable and executable` | W+E 段（API >= 26） | 修正链接脚本，使用独立段 |
| `program alignment cannot be smaller than system page size` | 4KiB 的库运行在 16KiB 的系统上 | 以 16KiB 对齐重新构建，或启用兼容模式 |

每条错误消息都经过精心设计，包含了库名、命名空间上下文，并在适用时提供指向促使该错误或异常产生的 Android 错误追踪条目的引用。

### 7.6.8 性能考量

链接器的性能直接影响应用启动时间和系统启动时间。关键的性能特征：

**重定位处理：**

-   模板特化的 `process_relocation_impl<Mode>` 生成了三条独立的代码路径，消除了常见情况下的分支开销。
-   符号缓存在典型工作负载下可减少 80% 以上的冗余哈希表查找。
-   `__predict_false` 和 `__predict_true` 提示可指导编译器的分支预测优化。

**ELF 加载：**

-   `ElfReader` 使用 `MappedFileFragment` 实现头部的零拷贝读取（使用 mmap 而非 read）。
-   段映射使用 `MAP_FIXED | MAP_PRIVATE`，这告诉内核直接替换现有的 PROT_NONE 映射，而无需创建新的 VMA（Virtual Memory Area，虚拟内存区域）。
-   透明大页（`MADV_HUGEPAGE`）可减少大型可执行段的 TLB（Translation Lookaside Buffer，快表）压力。

**内存管理：**

-   块分配器避免了为链接器内部结构体使用 malloc/free 的开销。
-   `purge_unused_memory()` 在将控制权交给应用之前被调用，归还不再需要的任何内部缓冲区。
-   RELRO 保护可防止对已解析的 GOT 条目的意外写入，从而改善缓存行为（只读页面可在进程间共享）。

**启动计时：**

当设置 `LD_DEBUG=timing` 时，链接器会记录并报告其总执行时间：

```
LINKER TIME: /system/bin/app_process64: 15234 microseconds
```

典型值从简单可执行文件的 5 毫秒到具有许多原生依赖项的应用的 50 毫秒以上不等。Android 团队持续优化此代码路径，因为它直接影响用户感知的应用启动延迟。

---
## 7.7 Android 17 中的变化

Android 17 中的 Bionic 并非重新设计，而是沿着既定路线持续进行加固和性能优化的积累：更严格的内存安全、16KiB 页面大小过渡，以及逐步减少手写汇编的使用。本节汇总了在 17 设备上阅读或调试原生代码时最可能浮现的变化。

### 7.7.1 进程创建：clone3 与 SME 状态

Android 17 为 libc 添加了正式的 `clone3()` 封装。早期代码只能通过原始的 `syscall()` 接口访问 `clone3` 系统调用；现在有了一个一等函数，具备参数验证以及与 `clone()` 同样用于保持 Bionic 线程 ID 缓存一致性的序言和尾声簿记。

摘自 `bionic/libc/bionic/clone.cpp`（第 161-180 行）：

```cpp
int clone3(struct clone_args* cl_args, size_t size, int (*fn)(void*), void* arg) {
  bool invalid_args = (cl_args == nullptr) || ((cl_args->flags & CLONE_VM) && fn == nullptr) ||
                      (fn == nullptr && cl_args->stack != 0) ||
                      (fn != nullptr && cl_args->stack == 0);
  if (invalid_args) {
    errno = EINVAL;
    return -1;
  }
  clone_id_info ciinfo = clone_prologue(cl_args->flags);
  int clone_result;
  if (fn != nullptr) {
    clone_result = __bionic_clone3(cl_args, size, fn, arg);
  } else {
    clone_result = syscall(SYS_clone3, cl_args, size);
  }
  return clone_epilogue(ciinfo, clone_result);
}
```

该函数在 API 级别 38 中引入（`bionic/libc/libc.map.txt`），位于通用 seccomp 允许列表（`bionic/libc/SECCOMP_ALLOWLIST_COMMON.TXT`），当提供子进程入口函数时，它会进一步分发到架构存根 `__bionic_clone3`，例如在 `bionic/libc/arch-arm64/bionic/__bionic_clone.S` 中。

进程创建还新增了对 Arm 可伸缩矩阵扩展（Scalable Matrix Extension）的正确处理。根据 AAPCS64，SME 的 `ZA` 数组在 `vfork()` 中是私有的，返回时的状态必须为“off”。Bionic 现在会在入口处显式禁用该状态，而非假定调用者已完成此操作。

摘自 `bionic/libc/arch-arm64/bionic/vfork.S`（第 35-43 行）：

```asm
    // AAPCS64 defines SME ZA interface as private for vfork(), which means
    // that ZA state on entry can be "dormant" or "off", while on return it
    // can be unchanged or "off". Handling the dormant state would make the
    // code unnecessary complex, so for simplicity turn ZA state off on entry
    // which ensures that the state on return will be "off" as well.
    str lr, [sp, #-16]!
    // ...
    bl __arm_za_disable
```

相同的 `ZA` 清除操作也应用于 `clone()` 中，因此任一调用路径都不会将流式 SME 状态泄漏到新创建的线程或进程中。

### 7.7.2 可移植 SIMD 与 FreeBSD 字符串函数更新

字符串和内存操作例程继续从定制汇编向可移植方向迁移。如第 7.1.7 节所述，Android 17 引入了 `bionic/libc/portable-simd/`，这是一组基于 Google 的 Highway SIMD 库以模板方式编写一次、按向量类型实例化的向量字符串函数，首批迁移的包括 `strlen`、`memchr`、`strspn` 和 `strcspn`。在 x86-64 平台上，部分函数已切换至 FreeBSD 的优化实现，而 `strtok`、`strpbrk` 和 `strsep` 则基于 Bionic 自身的 `strcspn`/`strspn` 进行了重写（见 `bionic/libc/bionic/string.cpp`）。最终效果是减少了需维护的特定架构汇编文件，同时保持了大部分性能。

在 AArch64 上，IFUNC 解析器所选择的优化例程依然来自 Arm 的 `arm-optimized-routines` 项目（位于 `external/arm-optimized-routines/`），它们被以静态库 `libarm-optimized-routines-string` 和 `libarm-optimized-routines-mem` 的形式引入 libc。更新该导入即是新的微架构调优的落地方式。

### 7.7.3 分配器：新增 mallopt 选项与 reallocarray

Scudo 仍然是默认分配器，通过 `malloc_common.cpp` 进行分发，如第 7.1.3 节所述。Android 17 添加了两个可见的改进。首先，`reallocarray` 已成为分配器调度表中的正式成员，而非薄封装，以便调试和钩子分配器拦截其带溢出检查的乘法。其次，新增的快速清理 `mallopt()` 选项可以让内存压力的响应者在不阻塞的情况下快速归还空闲内存。

摘自 `bionic/libc/include/malloc.h`（第 240-248 行）：

```cpp
/**
 * mallopt() option to immediately purge all possible memory back to
 * the kernel. This call will execute fast and might not release as
 * much memory to the kernel as a normal purge call. This is meant to
 * be used frequently but not block for a long period of time. The value
 * is ignored.
 *
 * Available since API level 37.
 */
#define M_PURGE_FAST (-105)
```

`M_PURGE_FAST` 是对现有 `M_PURGE`（API 31）和 `M_PURGE_ALL`（API 34）的补充：一个希望在每次内存压力信号时缩减堆的守护进程可以调用它，而无需冒长时间停顿的风险。

### 7.7.4 16KiB 页面大小：细粒度兼容性保护

16KiB 页面大小的过渡是本领域正在进行的最大变更。第 7.3.7 节介绍了兼容性加载器；Android 17 的贡献是使 RWX 回退方案的宽松程度大幅降低。当一个 4KiB 段边界落在 16KiB 页面的中间时，早期加载器会将整个跨界的区域映射为可读可写可执行。现在，`soinfo::protect_16kib_app_compat_middle_pages()`（`bionic/linker/linker_phdr_16kib_compat.cpp`）将可写可执行的窗口限制为仅真实跨权限边界的页面，并在重定位完成后恢复更严格的权限。新增的 `RWX_MiddlePageProtection` 回归测试保护了这一行为。该兼容性代码现已足够庞大，因此被放置于独立的编译单元中，与 `linker_phdr.cpp` 分离。

### 7.7.5 链接器加固：XOM、BTI 注释与带标签地址的关注

值得提及的三项链接器侧加固变更：

- **链接器二进制的仅执行内存（XOM）**：之前的回退曾禁用了链接器中的 XOM；Android 17 通过从 `bionic/linker/Android.bp` 的构建配置中删除禁用行（同步清理了 `bionic/libc/Android.bp` 中的对应项）重新启用了它。XOM 使链接器自身的代码页仅可执行（不可读），因此获得读权限的攻击者无法反汇编加载器以寻找指令序列。这是一个构建级别而非源码级别的变更。

- **完整的 BTI 覆盖**：链接器和 Oryon 汇编例程补齐了缺失的分支目标识别（Branch Target Identification）指令及 `.note.gnu.property` 条目。每个可由间接分支到达的汇编入口点现在都发出 `NOTE_GNU_PROPERTY()`（例如，参见 `bionic/libc/arch-arm64/oryon/memcpy-nt.S` 的尾部），因此启用 BTI 的代码可以无故障地调用这些例程。

- **带标签地址的规约**：链接器现在仅在可读段且仅为数据符号时才调用 `get_tagged_address`，并将可读段检查移到了 MTE 检查之后。这些避免了将内存标签应用于进程不允许解引用的地址，这之前在 MTE 硬件上可能将无害的重定位变为错误。

### 7.7.6 LFI：用于进程内沙箱的最小化 Libc 和 Libm

Android 17 添加了用于 **LFI（轻量级故障隔离，Lightweight Fault Isolation）** 的基础框架。LFI 是一种进程内沙箱机制，通过工具链中的汇编重写阶段实现（`build/soong/cc/lfi.go`）。为 LFI 编译的代码在同一地址空间内的软件强制沙箱中运行，这意味着它无法链接到常规的 libc 和 libm。

为此，Bionic 提供了精简且可静态链接的变体：

```
// bionic/libc/Android.bp
cc_library_static {
    name: "libc_lfi",
    // ...
    whole_static_libs: ["libarm-optimized-routines-mem"],
    lfi_supported: true,
}
```

`libm_lfi` 是配套的数学库（`bionic/libm/Android.bp`），由少量 FreeBSD `msun` 源码加上 `libarm-optimized-routines-math` 构建而成。这些库刻意保持最小化：仅为沙箱化模块提供必要的 C 和数学运行时，并标记了 `lfi_supported: true`，使得 Soong 能构建出 LFI 变体。两个模块均对构建系统可见，以便其他启用 LFI 的项目能依赖它们。LFI 本身（位于 `external/lfi` 和 `system/lfi` 的沙箱运行时）超出了本章范围；与此相关的重点是 Bionic 现在为其提供了所需的 C 库基底。

### 7.7.7 内核头文件与身份标识

两个较小的更新补充了全景。Bionic 的清理过内核 UAPI 头文件已更新至 Linux 6.19（`bionic/libc/kernel/uapi/linux/version.h` 报告 `LINUX_VERSION_MAJOR 6`，`LINUX_VERSION_PATCHLEVEL 19`），这便是新的系统调用号和结构体定义到达用户空间的方式。

Android 17 还为新的平台守护进程引入了一些预留的 user ID，定义于 `system/core/libcutils/include_outside_system/cutils/android_filesystem_config.h`：`AID_PMGD`（1098，进程内存守护进程）以及软件定义车辆（Software Defined Vehicle）代理 `AID_SDV_SD_AGENT`、`AID_SDV_DT_AGENT`、`AID_SDV_RPC_AGENT` 和 `AID_SDV_INIT_OPEN_DICE`（1099-1102）。Bionic 的 `getpwnam`/`getgrnam` 查询会解析这些名称，这也是为什么尽管 ID 本身定义在 Bionic 树之外，该变更仍表现为 Bionic 的 `grp_pwd` 测试中的新条目。

---
## 7.8 参考表与交叉引用

本小节汇集了支撑本章其余部分的参考材料：各架构的系统调用约定、`ld.config.txt` 语法、术语表以及指向相关章节的指引。

### 7.8.1 特定架构的系统调用约定

为方便从事特定架构工作的读者，以下参考表列出 Bionic（Android 标准 C 库）所支持全部五种架构的系统调用约定：

| 架构 | 系统调用号 | 参数1 | 参数2 | 参数3 | 参数4 | 参数5 | 参数6 | 指令 | 返回值 |
|-------------|---------------|-------|-------|-------|-------|-------|-------|-------------|--------|
| arm | r7 | r0 | r1 | r2 | r3 | r4 | r5 | `swi #0` | r0 |
| arm64 | x8 | x0 | x1 | x2 | x3 | x4 | x5 | `svc #0` | x0 |
| x86 | eax | ebx | ecx | edx | esi | edi | ebp | `int $0x80` | eax |
| x86_64 | rax | rdi | rsi | rdx | r10 | r8 | r9 | `syscall` | rax |
| riscv64 | a7 | a0 | a1 | a2 | a3 | a4 | a5 | `ecall` | a0 |

出错时，返回值落在 [-4095, -1] 区间内（或用 Bionic 的说法是 [-MAX_ERRNO, -1]）。Bionic 的桩（stub）代码会将该值取反，并通过 `__set_errno_internal` 存入 `errno`（错误码）中。

注意 x86 的特殊情况：32 位 x86 只有六个寄存器可用于系统调用参数，且套接字操作通过带子命令号的 `socketcall` 系统调用进行多路复用。这种多路复用在其他所有架构上均不存在。

### 7.8.2 链接器配置文件格式

为完整性起见，以下列出 `ld.config.txt` 文件格式的语法，链接器在启动时解析该文件：

```
config     := section*
section    := "[" name "]" newline property*
property   := name "=" value newline
            | name "+=" value newline

# Namespace properties
namespace.<ns>.search.paths = <colon-separated-paths>
namespace.<ns>.permitted.paths = <colon-separated-paths>
namespace.<ns>.asan.search.paths = <colon-separated-paths>
namespace.<ns>.asan.permitted.paths = <colon-separated-paths>
namespace.<ns>.hwasan.search.paths = <colon-separated-paths>
namespace.<ns>.hwasan.permitted.paths = <colon-separated-paths>
namespace.<ns>.isolated = true|false
namespace.<ns>.visible = true|false
namespace.<ns>.links = <comma-separated-ns-names>
namespace.<ns>.link.<target>.shared_libs = <colon-separated-libs>
namespace.<ns>.link.<target>.allow_all_shared_libs = true|false
namespace.<ns>.allowed_libs = <colon-separated-libs>

# Section selectors
dir.<section> = <path-prefix>
additional.namespaces = <comma-separated-ns-names>
```

路径中的 `${LIB}` 占位符在 32 位系统上展开为 `lib`，在 64 位系统上展开为 `lib64`。`$ORIGIN` 占位符展开为包含请求库的目录。

### 7.8.3 关键术语表

| 术语 | 定义 |
|------|-----------|
| **ASLR** | 地址空间布局随机化（Address Space Layout Randomization），对内存布局进行随机化 |
| **BTI** | 分支目标识别（Branch Target Identification），ARM 安全特性 |
| **CFI** | 控制流完整性（Control Flow Integrity），防止间接调用劫持 |
| **DT_NEEDED** | 动态表条目，列出一个必需的依赖项 |
| **DT_RUNPATH** | 动态表条目，包含额外的库搜索路径 |
| **ELF** | 可执行与可链接格式（Executable and Linkable Format），可执行文件的二进制格式 |
| **GOT** | 全局偏移表（Global Offset Table），存放已解析符号的地址 |
| **IFUNC** | 间接函数（Indirect Function），运行时解析的函数选择机制 |
| **LFI** | 轻量级故障隔离（Lightweight Fault Isolation），进程内软件沙箱 |
| **LL-NDK** | 低层级 NDK（Low-Level NDK），面向供应商的始终可用的库 |
| **Load Bias** | 加载偏移，ELF 虚拟地址与实际内存地址之间的差值 |
| **MTE** | 内存标记扩展（Memory Tagging Extension），ARM 内存安全特性 |
| **PLT** | 过程链接表（Procedure Linkage Table），实现延迟符号解析 |
| **PMD** | 页中间目录（Page Middle Directory），2MB 页表项 |
| **RELRO** | 只读重定位（Relocation Read-Only），用于强化 GOT 的安全性 |
| **Seccomp-BPF** | 安全计算与伯克利包过滤器（Secure Computing with Berkeley Packet Filter） |
| **SME** | 可扩展矩阵扩展（Scalable Matrix Extension），具备私有 ZA 状态的 ARM 矩阵数学特性 |
| **soinfo** | 共享对象信息（Shared Object Info），链接器为已加载库维护的元数据 |
| **soname** | 共享对象名称（Shared Object Name），库的规范标识符 |
| **TLS** | 线程局部存储（Thread-Local Storage），每线程变量 |
| **VNDK** | 供应商 NDK（Vendor NDK），为 Treble 提供的版本化库接口 |
| **VNDK-SP** | VNDK 同进程（VNDK Same-Process），在框架进程中加载的库 |
| **VDSO** | 虚拟动态共享对象（Virtual Dynamic Shared Object），内核映射到用户空间的系统调用实现 |
| **W^X** | 写与执行互斥（Write XOR Execute），防止页面同时具备写和执行权限的安全策略 |
| **XOM** | 只执行内存（Execute-Only Memory），不可读取的代码页 |

### 7.8.4 延伸阅读与交叉引用

本章涵盖的主题与本书其他若干章节相关联：

- **第4章（启动与初始化）**：init 进程是第一个用户空间进程，也是 Bionic 和动态链接器的首批使用者之一。要理解链接器第一阶段初始化的特殊情况（无 arc4random、无 `/proc`），就需要理解启动流程。

- **第5章（内核）**：第7.2节所描述的系统调用接口是用户空间与内核空间的分界。seccomp-BPF 过滤器由内核的 seccomp 基础设施强制执行。

- **第9章（Binder IPC）**：Binder 是 `ioctl` 系统调用最频繁的使用者，这正是 `ioctl` 位于 seccomp 优先级列表中的原因。Binder 驱动程序的文件描述符是链接器交出控制权后，任何 Android 进程最先打开的对象之一。

- **第18章（ART 运行时）**：ART 运行时大量使用 `dlopen()` 加载 JNI 库，而 `libnativeloader` 则创建每个应用的链接器命名空间。ART 的 OAT 文件通过第7.3节所述的同一 ELF 加载管线载入。

- **第10章（HAL 与 HIDL）**：同进程 HAL（SP-HAL）机制依赖 `sphal` 链接器命名空间，将供应商 HAL 实现直接加载到框架进程中，同时维持命名空间隔离。

- **第40章（安全）**：本章描述的内存安全特性，如内存标记扩展（MTE）、控制流完整性（CFI）、FORTIFY_SOURCE、seccomp-BPF、W^X、RELRO 以及只执行内存（XOM），构成了 Android 原生代码安全模型的基础。链接器的命名空间隔离也是 Treble 安全边界的关键组件。
## 7.9 试一试：检查 Bionic 与链接器（linker）

以下实验仅使用标准 Android 设备或模拟器（通过 `adb shell`）上可用的工具，外加宿主机 NDK 工具链。

1. **观察链接器的工作。** 启用链接器调试信息后运行一个二进制文件，并查看重定位统计与耗时：

   ```bash
   adb shell setenforce 0   # only on a debug build, to allow the env var
   adb shell 'LD_DEBUG=statistics,timing /system/bin/app_process64 / com.android.commands.am.Am 2>&1' | head
   ```

   查找 `RELO STATS` 行（绝对/相对/符号计数及缓存命中，来自 `bionic/linker/linker_relocate.cpp` 中的 `print_linker_stats`）和 `LINKER TIME` 行。

2. **使用内置 ldd 列出二进制的依赖项。** 该链接器同时充当 `ldd`（参见第 7.6.6 节）：

   ```bash
   adb shell linker64 --list /system/bin/surfaceflinger
   ```

   它会加载每一个依赖项并输出其路径，然后在运行构造函数之前退出。

3. **读取生成的链接器配置。** 查看 `linkerconfig` 在启动时产生的命名空间（namespace）与链接（第 7.4.6 节）：

   ```bash
   adb shell cat /linkerconfig/ld.config.txt | head -60
   ```

   将 `[system]`、`[vendor]` 和 APEX 相关部分与 `system/linkerconfig/contents/namespace/` 中的命名空间构建器进行对照。

4. **确认内核头文件的版本提升。** 验证此设备的 libc 是否基于 Linux 6.19 UAPI 头文件构建（第 7.7.7 节）：

   ```bash
   grep -A2 LINUX_VERSION_MAJOR \
     $ANDROID_BUILD_TOP/bionic/libc/kernel/uapi/linux/version.h
   ```

5. **触发快速回收。** 在 native 代码中调用 `mallopt(M_PURGE_FAST, 0)`（第 7.7.3 节），并通过 `adb shell dumpsys meminfo <pid>` 观察调用前后进程的 RSS，与更慢的 `mallopt(M_PURGE, 0)` 进行对比。
## 总结

本章追溯了从 Android 原生执行环境的最底层——由 `SYSCALLS.TXT` 生成的系统调用桩代码、「seccomp-BPF（安全计算-伯克利包过滤器）」过滤器（用于限制可被调用的系统调用）——到提供 POSIX 基础的 C 库，再到负责协调库加载、符号解析和命名空间隔离的「动态链接器（dynamic linker）」的完整路径。

关键要点：

1.  **Bionic 专为 Android 而生。** 其 BSD 许可证、小体积、快速启动以及与 Android 的深度集成，使其与 glibc 有本质区别。针对不同架构的 IFUNC（间接函数）分发（包含针对 MOPS、Oryon、NEON、MTE 等特性的路径）展示了在核心操作上投入的性能工程。

2.  **系统调用接口是自动生成的，而非手写。** `SYSCALLS.TXT` 结合 `gensyscalls.py` 的方案，为所有五种架构提供了单一真实来源，并且以声明式的方式处理了特定于架构的问题（如 32 位的 UID 调用、socketcall 多路复用、time64 变体）。

3.  **Seccomp-BPF 在系统调用层面创建了安全边界。** 通过组合「允许列表（allowlist）」和「阻止列表（blocklist）」（并对 `futex` 和 `ioctl` 进行优先级优化），限制了应用进程的内核攻击面，同时能够感知架构的 BPF 程序则处理了双 ABI 系统。

4.  **动态链接器是所有原生代码的守门人。** 其 ElfReader 负责验证和加载 ELF 文件，并提供了 ASLR（地址空间布局随机化）增强、16KiB 页面兼容性以及 BTI（分支目标识别）支持。重定位引擎则通过基于模板的快速路径和符号缓存来实现高性能。

5.  **链接器命名空间强制执行 Treble 架构边界。** 由 `linkerconfig` 配置的 `android_namespace_t` 结构体，为平台（platform）、供应商（vendor）和产品（product）代码创建了相互隔离的“世界”。LL-NDK 和 VNDK 库在这些世界之间提供了受控接口，而豁免列表则为旧版应用维护了向后兼容性。

这些组件共同构成了每一个 Android 进程赖以运行的原生运行时基础。对于任何从事 Android 系统级开发、调试库加载问题或实现平台安全特性的人来说，理解它们都是必不可少的。

Android 17 并未重塑、而是强化了这一基础：提供了一个一流的 `clone3()` 封装（具备感知 SME 的进程创建能力），将字符串处理例程迁移至可移植的 SIMD 和 FreeBSD 导入版本，提供了更快的 `mallopt` 清理操作，为 16KiB 页面兼容回退机制引入了细粒度保护，在链接器中重新启用了仅执行内存和完整的 BTI 覆盖，并引入了 `libc_lfi`/`libm_lfi` 底层支持，以实现进程中沙箱（见第 7.7 节）。

理解 Bionic 和动态链接器是系统层面理解 Android 的基础。每一个原生组件——从 init 守护进程到最复杂的图形管线——都会经过这里所记录的代码路径。

### 关键源文件参考

| 文件 | 路径 | 用途 |
|------|------|---------|
| SYSCALLS.TXT | `bionic/libc/SYSCALLS.TXT` | 系统调用定义 |
| gensyscalls.py | `bionic/libc/tools/gensyscalls.py` | 桩代码生成器 |
| SECCOMP_BLOCKLIST_APP.TXT | `bionic/libc/SECCOMP_BLOCKLIST_APP.TXT` | 应用被阻止的系统调用 |
| SECCOMP_ALLOWLIST_APP.TXT | `bionic/libc/SECCOMP_ALLOWLIST_APP.TXT` | 应用额外允许的系统调用 |
| SECCOMP_ALLOWLIST_COMMON.TXT | `bionic/libc/SECCOMP_ALLOWLIST_COMMON.TXT` | 所有进程额外允许的系统调用 |
| SECCOMP_BLOCKLIST_COMMON.TXT | `bionic/libc/SECCOMP_BLOCKLIST_COMMON.TXT` | 通用的被阻止系统调用 |
| SECCOMP_PRIORITY.TXT | `bionic/libc/SECCOMP_PRIORITY.TXT` | 热路径系统调用 |
| seccomp_policy.cpp | `bionic/libc/seccomp/seccomp_policy.cpp` | BPF 过滤器生成 |
| syscall.S (arm64) | `bionic/libc/arch-arm64/bionic/syscall.S` | AArch64 系统调用入口 |
| __bionic_clone.S (arm64) | `bionic/libc/arch-arm64/bionic/__bionic_clone.S` | clone/clone3 桩代码 |
| clone.cpp | `bionic/libc/bionic/clone.cpp` | clone()/clone3() 封装 |
| ifuncs.cpp (arm64) | `bionic/libc/arch-arm64/ifuncs.cpp` | IFUNC 解析器 |
| portable-simd | `bionic/libc/portable-simd/` | 基于 Highway 的可移植 SIMD 字符串处理例程 |
| string.cpp | `bionic/libc/bionic/string.cpp` | 可移植的/FreeBSD 字符串函数 |
| malloc.h | `bionic/libc/include/malloc.h` | mallopt 开关（M_PURGE_FAST 等） |
| libc_init_dynamic.cpp | `bionic/libc/bionic/libc_init_dynamic.cpp` | 动态初始化 |
| libc_init_common.cpp | `bionic/libc/bionic/libc_init_common.cpp` | 通用初始化 |
| malloc_common.cpp | `bionic/libc/bionic/malloc_common.cpp` | 分配器分发 |
| pthread_create.cpp | `bionic/libc/bionic/pthread_create.cpp` | 线程创建 |
| linker.cpp | `bionic/linker/linker.cpp` | 链接器核心逻辑 |
| linker_main.cpp | `bionic/linker/linker_main.cpp` | 链接器入口和主要流程 |
| linker_phdr.cpp | `bionic/linker/linker_phdr.cpp` | ELF 加载 |
| linker_phdr_16kib_compat.cpp | `bionic/linker/linker_phdr_16kib_compat.cpp` | 16KiB 页面兼容性加载器 |
| linker_relocate.cpp | `bionic/linker/linker_relocate.cpp` | 重定位处理 |
| linker_namespaces.h | `bionic/linker/linker_namespaces.h` | 命名空间结构体 |
| linker_soinfo.h | `bionic/linker/linker_soinfo.h` | soinfo 定义 |
| linker_config.cpp | `bionic/linker/linker_config.cpp` | 配置文件解析器 |
| dlfcn.cpp | `bionic/linker/dlfcn.cpp` | dlopen/dlsym API |
| version.h | `bionic/libc/kernel/uapi/linux/version.h` | 经过净化的内核头文件版本 |
| lfi.go | `build/soong/cc/lfi.go` | LFI 构建集成 |
| vndk.go | `build/soong/cc/vndk.go` | VNDK 构建设置 |
| main.cc | `system/linkerconfig/main.cc` | linkerconfig 入口点 |
| systemdefault.cc | `system/linkerconfig/contents/namespace/systemdefault.cc` | 系统命名空间 |
| vendordefault.cc | `system/linkerconfig/contents/namespace/vendordefault.cc` | 供应商命名空间 |
| vndk.cc | `system/linkerconfig/contents/namespace/vndk.cc` | VNDK 命名空间 |
| system_links.cc | `system/linkerconfig/contents/common/system_links.cc` | Bionic 库链接 |