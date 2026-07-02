# 第 43 章：LFI 进程内沙箱

Android 一直使用其能采取的最重隔离手段——独立进程——来隔离不受信任的原生代码。软件媒体编解码器就是最典型的例子。由于格式错误的音频或视频帧可能会在 C 解码器中引发缓冲区溢出，AOSP 将软件编解码器运行在它们自己经加固的 APEX 进程（`com.android.media.swcodec`）中，并通过 Binder 进行通信。这样一来，`libopus` 或 AAC 解码器中的内存损坏漏洞便无法渗透到应用或媒体服务器中。这种隔离是真实的，但并非没有代价：每个解码后的帧都要跨越进程边界，缓冲区通过 ashmem 和 Binder 共享，而且必须创建、调度并保持整个进程的活跃状态。

Android 17 引入了一种更轻量级的隔离原语：**轻量级故障隔离（Lightweight Fault Isolation，LFI）**。LFI 将不受信任的原生库的内存访问和控制流限制在其所在宿主进程地址空间的一个保留区域内，并由验证器证明机器码无法逃逸该区域来强制执行。不受信任的解码器在进程内运行，但被证明无法读写其沙箱之外的内容、无法跳转到沙箱之外的代码、也无法直接发起系统调用。这里没有第二个进程、没有 Binder 跳转、也没有跨地址空间边界的缓冲区拷贝，但解码器中的内存安全缺陷仍被限制在沙箱内部。

第一个面向生产的消费者恰恰是最初促成 swcodec 的场景：一个运行在媒体 APEX 内部的软件 Opus 解码器，由 LFI 代替（或与独立进程模型并行）进行沙箱隔离。本章将解释 LFI 是什么及其所服务的威胁模型、树内胶水层（`system/lfi`）与外部工具链（`external/lfi`）之间的验证器/运行时/绑定分离、沙箱化编解码器的编译与加载方式、用于构建它的 Soong LFI 工具链，以及将不受信任的代码拉回它原本被隔离的进程时所面临的安全性权衡。
## 43.1 LFI 是什么以及威胁模型

### 43.1.1 软件故障隔离的现代化实现

LFI 是一种软件故障隔离（Software-Fault-Isolation，SFI）方案：其核心理念是，如果每个内存访问和每个控制转移都通过*指令本身*限制在一个沙箱区域内，那么你就可以在自己的地址空间中安全地运行不受信任的机器码。经典的 SFI（Google Native Client 及其前身）通过在进行加载、存储或跳转之前对每个地址的高位进行掩码操作来实现这一点，从而使沙箱指针永远无法指向非 2 的幂次方对齐区域之外的内存。LFI 是这一研究方向上的现代化、研究级后继成果；`system/lfi/README.md` 为读者提供了斯坦福 LFI 论文和 LLVM LFI 文档作为背景资料。

其关键特性在于：安全性不依赖于对不受信任代码的信赖。它依赖于平台*确实*信任的两个方面：

1. 一个**编译器流程**，仅生成沙箱安全的指令序列（掩码后的地址、受限制的控制流、一个保存沙箱基址的预留寄存器）；
2. 一个**验证器**，逐条指令重新检查编译后的二进制文件，并拒绝加载任何可能逃逸的内容——因此即使是恶意或编译错误的库也无法通过这一关卡。

由于这一保证在加载时由验证器重新建立，因此威胁模型并不要求信任生成二进制文件的工具链。验证器体积小、可审计，并且是真正的信任根。

### 43.1.2 威胁模型：无需第二个进程的内存安全

LFI 保护的对象是**宿主进程**——对于第一个消费者而言，即媒体 swcodec 进程，并由此延伸到它所持有的缓冲区和凭据。对手是一个畸形的媒体比特流，它会在不受信任的 C 解码器内部触发未定义行为（越界读/写、释放后使用、类型混淆）。如果没有 LFI，平台唯一的结构性应对方案是将该解码器放入另一个进程，这样一次损坏错误的爆炸半径仅限于一个牺牲进程。LFI 提供了另一种隔离边界：解码器在进程内运行，但经过验证的机器码确保它只能访问自己的沙箱区域，只能将控制权转移到沙箱内经过验证的目标，并且无法发起任意系统调用——每一个“系统调用”都变成回叫一个可信运行时的调用，由该运行时决定允许哪些操作。

LFI *并非*是针对侧信道的机密性边界，也不是针对解码器允许行为中逻辑漏洞的防御手段。它是一个**内存安全**边界：它将“此编解码器存在堆溢出”从过程危害原语转化为一个受控的故障。源码中的如实描述也反映了这一点——`MediaCodecInfo::getSecurityModel()` 将 LFI 路径报告为 `SECURITY_MODEL_MEMORY_SAFE`，区别于 `SECURITY_MODEL_SANDBOXED`（独立进程）模型，而非宣称两者等价（`frameworks/av/media/libmedia/MediaCodecInfo.cpp:199`）。

下图对比了针对同一不受信任解码器的两种隔离策略。

#### 独立进程沙箱与 LFI 进程内沙箱

__MERMAID_cee6b694
## 43.2 验证器、运行时与绑定分离

Android 中的 LFI 分布在两个仓库中，它们扮演着截然不同的角色。位于 `system/lfi` 树内的仓库保存了每个沙盒库所需的「共享胶水代码」。而 `external/lfi` 树则包含了「上游工具链」——即验证器、运行时、绑定生成器以及指令解码器。理解每个组件的作用是后续阅读编解码器集成的关键。

### 43.2.1 外部工具链（`external/lfi`）

`external/lfi` 是一个供应商提供的上游依赖。平台与之集成，但不会修改其内部实现。它包含六个组件，每个组件都是镜像到 AOSP 中的独立上游项目。

**`lfi-verifier`（构建 `lfi-verifier` 库和 `lfi-verify` 主机工具）。** 验证器是信任的根基。它在运行时被允许执行编译后的代码缓冲区之前，会扫描该缓冲区并判断每条指令是否满足沙盒安全要求。其公共接口是位于 `external/lfi/lfi-verifier/src/include/lfiv.h:36-46` 中的少数几个按架构定义的入口点：

```c
// external/lfi/lfi-verifier/src/include/lfiv.h:37-46
bool
lfiv_verify_arm64(char *code, size_t size, uintptr_t addr, struct LFIVOptions *opts);

bool
lfiv_verify_x64(char *code, size_t size, uintptr_t addr, struct LFIVOptions *opts);

bool
lfiv_verify_riscv64(char *code, size_t size, uintptr_t addr, struct LFIVOptions *opts);
```

`LFIVOptions` 结构体（`lfiv.h:12-26`）用于选择沙盒模型。有两种盒子类型（`lfiv.h:7-10`）：`LFI_BOX_FULL`，它同时约束加载和存储（及控制流）；以及 `LFI_BOX_STORES`，一种较弱的仅存储模式。它还可以保留一个「上下文寄存器」（`ctxreg`，`lfiv.h:19-22`）——在 arm64 上为 `x25`，在 x64 上为 `r15`——该寄存器禁止沙盒修改，并存储沙盒基地址。验证器通过链接下面的指令解码器来理解它正在检查的字节。

**`lfi-runtime`（构建 `liblfi`）。** 运行时在程序执行时负责管理沙盒。根据 `external/lfi/lfi-runtime/README.md`，它分为一个 `core` 层（负责预留虚拟地址空间、映射沙盒内存、控制进出沙盒的转移）和一个 `linux` 层（在 `core` 之上提供 Linux 模拟层，即主机调用处理）。核心对象模型由三个结构体组成，在 `external/lfi/lfi-runtime/core/include/lfi_core.h:16-28` 中有说明：

- `LFIEngine` ——“跟踪一个大的虚拟内存池，并管理从该池中分配沙盒。”
- `LFIBox` ——“为沙盒预留的虚拟地址空间区域。每个沙盒对应一个 `LFIBox` 对象。”
- `LFIContext` ——“一个沙盒执行上下文，跟踪沙盒的寄存器、线程指针、栈，以及对相应 `LFIBox` 的引用。”每个沙盒线程有一个上下文。

`LFIOptions`（`lfi_core.h:30-64`）携带盒子大小、一个必须与验证器一致的 `stores_only` 开关，以及一个故意令人不安的 `no_verify` 标志（其注释标记为“(unsafe)”）——验证默认开启，关闭它则意味着明确选择退出。

**`lfi-bind`（一个 Go 工具）。** 沙盒库不会被直接调用；主机通过生成的中转函数（trampolines）来调用它们。`external/lfi/lfi-bind/README.md` 描述了该工具：“它生成初始化库沙盒的例程，以及调用库中函数的中转函数。”工作流程（README 第 20-31 行）为：使用 LFI 编译器将库编译为 `.a` 文件；将其作为静态-PIE 重新链接到 `boxrt`，生成 `.lfi` 沙盒镜像；对该镜像运行 `lfi-bind`，生成一个初始化文件和一个中转函数文件；然后将这些文件编译到主机中。生成的头部还定义了主机用于调用沙盒函数的 `LFI_CALL(fn, ...)` 宏（`external/lfi/lfi-bind/embed/lib.h.in:164）——你将在编解码器集成中随处可见该宏。

**`rlbox` 和 `rlbox-lfi`。** RLBox 是一个通用的沙盒 API：主机编写 `tainted<T>` 类型，从而强制编译器验证任何从沙盒传出的值。`external/lfi/rlbox-lfi/README.md` 将 LFI 插件描述为“与 RLBox 沙盒 API 的集成，以利用 LFI 编译器的沙盒功能。”在 AOSP 中，这是一个仅包含头文件的库（`rlbox_lfi_headers`）；它是手动编写中转函数的高级替代方案，虽然可用，但尚未被第一个编解码器使用者采用——Soong 的 `lfi.use_rlbox` 属性已连接，但被拒绝为“尚不支持”（`build/soong/cc/lfi.go:90-91`）。

**`disarm` 和 `fadec`。** 这些是验证器依赖的指令解码器：`disarm` 是一个快速、零依赖的 AArch64 解码器/编码器，`fadec` 是 x86-32/64 的等效解码器。验证器使用它们来分类它所检查的每条指令；它们本身不携带任何 LFI 策略。

### 43.2.2 树内胶水代码（`system/lfi`）

`system/lfi` 是少量的 Android 专用代码，每个沙盒库都会链接到它。根据 `system/lfi/README.md`，它包含“在 Android 中编译 LFI 所需的、并在各个沙盒库之间共享的代码”，由三部分组成：

- **`boxrt`** ——“一组运行时桩函数，与沙盒库链接。”这是在沙盒*内部*运行以引导它的代码。其最小形式（`system/lfi/boxrt/boxrt_minimal.c`）将 `abort`、`lfi_brk` 和 `lfi_pause` 实现为原始的 `svc` 系统调用，并提供 `_lfi_malloc`/`_lfi_free` 系列函数以及中转函数所需的 `_lfi_ret` 返回序列。
- **`allocator`** ——“一个使用自旋锁的线程安全最小分配器”（`system/lfi/allocator/alloc.c`）。沙盒没有系统 libc，因此需要自己的堆；这个隐式空闲链表分配器通过 `lfi_brk` 获取内存，并使用原子自旋锁保护。
- **`relocator`** ——“一个最小加载器，为 `-static-pie` 执行重定位，这对于 `lfi-bind` 是必需的”（`system/lfi/relocator/relocate.c` 以及架构入口桩 `system/lfi/relocator/start.S`）。由于沙盒镜像是静态-PIE，必须在任何沙盒代码运行之前加载时应用其 `R_*_RELATIVE` 重定位；重定位器正是完成此操作，然后跳转到沙盒的 `runtime_main`。

这三部分组合成内置于沙盒库中的运行时镜像。验证器（受信任的主机组件）与 `boxrt`/`allocator`/`relocator`（不受信任的沙盒端代码）位于信任边界的两侧，尽管它们位于相邻的仓库中——沙盒内的胶水代码在运行之前也会被验证。

以下总结了这种分工。

#### LFI 组件间的信任边界

```mermaid
flowchart LR
  subgraph trusted["Trusted host side"]
    VER["lfi-verifier library<br/>(external/lfi/lfi-verifier)"]
    RUN["liblfi runtime<br/>(external/lfi/lfi-runtime)"]
    TRAMP["generated trampolines<br/>(lfi-bind LFI_CALL)"]
  end
  subgraph untrusted["Untrusted, inside the sandbox"]
    BOXRT["boxrt stubs<br/>(system/lfi/boxrt)"]
    ALLOC["spinlock allocator<br/>(system/lfi/allocator)"]
    RELOC["static-PIE relocator<br/>(system/lfi/relocator)"]
    LIB["the untrusted library<br/>(e.g. libopus)"]
  end
  DEC["disarm / fadec decoders"] --> VER
  VER -->|"checks before load"| LIB
  TRAMP -->|"enter / exit"| RUN
  RUN -->|"maps + runs"| LIB
```
## 43.3 使用 Soong LFI 工具链构建沙盒编解码器

将库编译为安全的机器码是验证器的前提条件，这属于构建系统的任务。Android 17 让 Soong 了解 LFI 交叉工具链，并以模块为单位选择加入。

### 43.3.1 Soong 中的 LFI 工具链

Soong 将 LFI 建模为一个与操作系统和架构并列选择的独立工具链。`build/soong/cc/config/toolchain.go` 将其工具链工厂映射的键设为 `[os][arch][lfi]`，其中 `registerLFIToolchainFactory` 注册了 `lfi=true` 槽位，而 `Toolchain` 接口暴露了 `Lfi() bool` 方法，以便 Soong 的其他部分可以查询某个变体是否是为 LFI 构建的。

arm64 LFI 工具链本身位于 `build/soong/cc/config/arm64_lfi_device.go`。它是普通 arm64 设备工具链的一个精简特化版本，带有 LFI 特定的 clang 目标三元组和强制的基础架构：

```go
// build/soong/cc/config/arm64_lfi_device.go:37-43
func (t *toolchainLFIArm64) ClangTriple() string {
	return "aarch64_lfi-unknown-linux-android30"
}

func (t *toolchainLFIArm64) Cflags() string {
	return "${config.Arm64Cflags} -mno-outline-atomics"
}
```

`aarch64_lfi-...` 三元组驱动 clang 的 LFI 汇编重写阶段——保留的上下文寄存器和掩码内存访问来自编译器，而非 Soong 标志。工厂还强制使用 `armv8-a`/`cortex-a53` 和 `branchprot`，因为如注释所述，“这是目前 LFI 编译器支持的全部” (`arm64_lfi_device.go:69-77`)。仅注册了 arm64 设备 (`arm64_lfi_device.go:85-87`)；17 版本中没有主机或 x86 LFI 工具链。

### 43.3.2 模块如何选择加入

`cc` 模块通过两个在 `build/soong/cc/lfi.go` 中解析的协同属性启用 LFI：

- `lfi_supported: true` 声明一个模块 *可能* 以 LFI 变体构建。
- `lfi: { enabled: true }`（在二进制文件上）实际启用它。`LFIProperties` 结构体（`build/soong/cc/lfi.go:39-45`）还包含 `stores_only` 和 `use_rlbox`，目前均被拒绝为不支持（`lfi.go:87-92`）。

`lfi.begin`（`build/soong/cc/lfi.go:77-97`）将 LFI 限制为仅 arm64 设备、非 SDK 变体，并强制执行 `lfi.enabled` 需要 `lfi_supported: true` 的约定：

```go
// build/soong/cc/lfi.go:77-85
func (lfi *Lfi) begin(ctx BaseModuleContext) {
	lfiEnabled := Bool(lfi.Properties.Lfi.Enabled)
	if ctx.Host() || ctx.Arch().ArchType != android.Arm64 || ctx.isSdkVariant() {
		lfiEnabled = false
	}

	if lfiEnabled && !ctx.Module().(*Module).IsLFISupported() {
		ctx.PropertyErrorf("lfi.enabled", "lfi_supported: true must be set if LFI is enabled for the module.")
	}
```

在二进制文件上启用 LFI 会沿着其静态依赖图向下传播：一个 `lfiTransitionMutator`（`build/soong/cc/lfi.go:149-255`）为 LFI 二进制文件的每个静态依赖创建一个 `lfi_stores_and_loads`（或 `lfi_stores_only`）变体，因此整个传递闭包都会用 LFI 工具链重新编译。这就是为什么 C 库和数学库需要自己的 LFI 构建：`libc_lfi`（`bionic/libc/Android.bp`）和 `libm_lfi`（`bionic/libm/Android.bp`）是仅 arm64、`nocrt`、`stl: "none"`、`lfi_supported: true` 的静态库，并限制在 swcodec APEX 内。沙盒库没有普通的 libc——它取而代之链接这些 LFI 构建的变体。

### 43.3.3 `system_lfi_defaults`

`system/lfi/Android.bp` 将每个沙盒库所需的通用设置收集到一个 `cc_defaults` 中：

```
// system/lfi/Android.bp:32-60
cc_defaults {
    name: "system_lfi_defaults",
    lfi_supported: true,
    stl: "none",
    system_shared_libs: [],
    nocrt: true,
    min_sdk_version: "apex_inherit",
    apex_available: [
        "com.android.media.swcodec",
    ],
    static_libs: [
        "libc_lfi",
        "libm_lfi",
    ],
    arch: {
        arm: { enabled: false },
        arm64: { enabled: true },
        x86: { enabled: false },
        x86_64: { enabled: false },
    },
}
```

这里的一切都源于沙盒模型：`stl: "none"` 和 `system_shared_libs: []` 因为沙盒没有普通的 C++ 或系统库；`nocrt: true` 因为 `boxrt`/`relocator` 提供启动代码，而不是普通的 CRT；`libc_lfi`/`libm_lfi` 作为唯一的库；仅 arm64；并且 `apex_available` 限制为 `com.android.media.swcodec`，这既记录了也强制要求第一个生产范围恰好是软件编解码器 APEX。

Opus 沙盒的端到端构建管道是以上所有环节的链式组合。

#### 构建时管道：从 libopus 源到经过验证的沙盒库

```mermaid
flowchart TD
  SRC["libopus source"] --> CC["LFI clang toolchain<br/>(aarch64_lfi triple, rewriting pass)"]
  CC --> LFILIB["libopus.a (LFI-built) + libc_lfi / libm_lfi"]
  LFILIB --> PIE["relink as static-PIE with boxrt + relocator"]
  PIE --> BIND["lfi-bind: generate init + trampolines"]
  BIND --> VER["lfi-verifier (LFI_BOX_FULL)"]
  VER -->|"errors=0"| OUT["libopus_lfi sandbox image<br/>(in com.android.media.swcodec)"]
  VER -->|"unsafe instruction"| FAIL["build/load rejected"]
```
## 43.4 加载并运行沙盒编解码器（Sandboxed Codec）

运行时消费者是媒体编解码栈。沙盒编解码器暴露的边界是 `libapexcodecs`；选择进程内 LFI 路径的开关是 `in_process_sw_codec_lfi` aconfig 标志；实际的沙盒解码器是 `C2ApexOpusDec`。

### 43.4.1 `libapexcodecs`：C ABI 边界

`libapexcodecs` 是一个稳定的 C ABI，允许可更新的媒体（swcodec）APEX 向框架暴露 Codec2 软件组件。其头文件（`frameworks/av/media/module/libapexcodecs/include/apex/ApexCodecs.h`）定义了一个不透明的 C 接口——`ApexCodec_ComponentStore`、`ApexCodec_Component` 以及 `ApexCodec_Component_create/start/flush/reset/process`——框架通过 `dlopen` 加载 `libcom.android.media.swcodec.apexcodecs.so` 来延迟加载实现（`frameworks/av/media/codec2/hal/client/ApexCodecsLazy.cpp:104`）。

对于 LFI 至关重要的，头文件还暴露了一对内存映射挂钩（memory-mapping hooks）。`ApexCodec_GetMapFn` 和 `ApexCodec_GetUnmapFn`（`ApexCodecs.h:275-297`）返回 `mmap`/`munmap` 形状的函数指针，头文件准确解释了它们存在的原因：

> 当编解码器在沙盒机制（如 LFI，轻量级故障隔离）下运行时，框架使用此接口处理内存缓冲区。在这种情况下，映射需要将地址放置在特定的沙盒区域中，以便沙盒库能够访问该指针。

沙盒解码器只能访问其盒子内部的地址，因此框架不能将映射在任意主机地址上的缓冲区直接交给它。这些挂钩允许沙盒提供映射，使缓冲区落在盒子内部。

### 43.4.2 `in_process_sw_codec_lfi` 标志

整个路径由一个单一的 aconfig 标志控制（`frameworks/av/media/aconfig/codec_fwk.aconfig:152-157`）：

```
flag {
  name: "in_process_sw_codec_lfi"
  namespace: "codec_fwk"
  description: "Feature flag for supporting in-process software codec using LFI"
  bug: "435023366"
}
```

该标志在两个地方被读取。首先，它控制编解码器如何通告其安全模型。`MediaCodecInfo::getSecurityModel()` 仅当该标志开启时，才将 ApexCodecs 拥有的组件报告为内存安全（`frameworks/av/media/libmedia/MediaCodecInfo.cpp:199-205`）：

```cpp
// frameworks/av/media/libmedia/MediaCodecInfo.cpp:199-205
int MediaCodecInfo::getSecurityModel() const {
    if (android::media::codec::provider_->in_process_sw_codec_lfi()) {
        if (mOwner == "codec2::__ApexCodecs__") {
            return SECURITY_MODEL_MEMORY_SAFE;
        }
    }
    return SECURITY_MODEL_SANDBOXED;
}
```

其次，它选择缓冲区映射函数。当标志开启时，codec2 客户端将默认的 `::mmap`/`::munmap` 替换为沙盒感知的映射函数，以便输入缓冲区被映射到盒子内部（`frameworks/av/media/codec2/hal/client/client.cpp:1906-1914`，以及常量线性块处 `:2031-2038`）：

```cpp
// frameworks/av/media/codec2/hal/client/client.cpp:1906-1914
if (__builtin_available(android 37, *)) {
    ApexCodec_MapFn mapFn = ::mmap;
    ApexCodec_UnmapFn unmapFn = ::munmap;
    if (android::media::codec::provider_->in_process_sw_codec_lfi()) {
        mapFn = ApexCodec_GetMapFn(mApexStore, mComponentName.c_str());
        unmapFn = ApexCodec_GetUnmapFn(mApexStore, mComponentName.c_str());
    }
    linearView->emplace(_C2BlockFactory::MapLinearWithMapper(
            *linearBlock, mapFn, unmapFn).get());
}
```

### 43.4.3 `C2ApexOpusDec`：盒子内部的编解码器

`C2ApexOpusDec`（`frameworks/av/media/module/libapexcodecs/C2ApexOpusDec.cpp`）是第一个被设计为在 LFI 沙盒中运行的解码器。它调用的 `libopus` 函数不是直接链接的，而是通过 `lfi-bind` 生成的 `libopus_lfi_bin_box` 垫片（shim）来访问（`#include "libopus_lfi_bin_box.h"`，`C2ApexOpusDec.cpp:37`）。在集成接口处发生了三件事。

**沙盒只初始化一次。** 一个 `SandboxInitializer` 单例在被互斥锁保护的情况下，恰好调用一次生成的盒子初始化函数（`C2ApexOpusDec.cpp:94-103`），解码器构造函数调用 `SandboxInitializer::Get().ensure()`（`:176`）：

```cpp
// frameworks/av/media/module/libapexcodecs/C2ApexOpusDec.cpp:94-103
bool ensure() {
    std::unique_lock lk(mMutex);
    if (mInit) {
        LOG(INFO) << "ensure: sandbox is already initialized";
        return true;
    }
    mInit = libopus_lfi_bin_box_init();
    LOG(INFO) << "ensure: sandbox is" << (mInit ? "" : " not") << " initialized.";
    return mInit;
}
```

**内存来自盒子内部。** 解码器将接触的分配使用沙盒堆，而非主机堆。`LfiAlloc` 是围绕生成的 `libopus_lfi_bin_box_malloc`/`_free` 的 RAII 包装器（`C2ApexOpusDec.cpp:71-85`），框架在 §43.4.2 中请求的映射挂钩则转发到盒子自身的 `mmap`/`munmap`（`C2ApexOpusDec.cpp:207-215`）：

```cpp
// frameworks/av/media/module/libapexcodecs/C2ApexOpusDec.cpp:207-215
void *C2ApexOpusDec::Map(void *addr, size_t size, int prot, int flags, int fd, off_t offset) {
    return ::libopus_lfi_bin_box_mmap(addr, size, prot, flags, fd, offset);
}

int C2ApexOpusDec::Unmap(void *addr, size_t size) {
    return ::libopus_lfi_bin_box_munmap(addr, size);
}
```

**每个编解码器调用都经过跳板。** 实际的解码工作仅通过 `LFI_CALL` 宏调用 `libopus`，该宏通过生成的跳板（trampoline）将调用路由到沙盒并返回——例如创建解码器（`C2ApexOpusDec.cpp:360`）和解码一帧（`:478`）：

```cpp
// frameworks/av/media/module/libapexcodecs/C2ApexOpusDec.cpp:360, 478
mDecoder = LFI_CALL(opus_multistream_decoder_create, /* ...args... */);
// ...
int numSamples = LFI_CALL(opus_multistream_decode, /* ...args... */);
```

由于解码器仅通过 `LFI_CALL` 访问，并且只接触盒子分配、盒子映射的内存，`opus_multiseam_decode` 中的破坏性错误可以污染沙盒堆，但无法触及宿主进程的内存——并且它无法进行系统调用，因为验证器保证唯一的退出路径是通过运行时的宿主调用处理程序返回。

端到端的运行时流程如下所示。

#### 运行时：通过 LFI 沙盒解码一帧

```mermaid
sequenceDiagram
    participant FW as Framework_codec2_client
    participant AC as libapexcodecs_C_ABI
    participant OD as C2ApexOpusDec
    participant RT as liblfi_runtime
    participant SBX as libopus_lfi_sandbox
    FW->>AC: ApexCodec_Component_create for __ApexCodecs__
    AC->>OD: construct decoder
    OD->>RT: libopus_lfi_bin_box_init, runs once
    FW->>AC: map input buffer via ApexCodec_GetMapFn
    AC->>OD: Map callback into the sandbox
    OD->>SBX: buffer mapped inside sandbox region
    FW->>AC: ApexCodec_Component_process for a frame
    AC->>OD: process
    OD->>RT: LFI_CALL opus_multistream_decode
    RT->>SBX: enter sandbox, verified code only
    SBX-->>RT: decoded PCM, faults contained in sandbox
    RT-->>OD: return value
    OD-->>FW: output buffer
```
## 43.5 安全权衡

LFI 改变了隔离问题的形态，而非严格地改善它，其中的权衡值得精确地加以说明。

**你获得的好处。** 解码器在进程内运行，因此无需 Binder 往返调用，也无需为每一帧处理跨进程缓冲区管道——相比独立进程模型，延迟更低、开销更小。内存安全保证不依赖于信任解码器甚至编译器，因为验证器（verifier）会重新检查最终的二进制文件并拒绝任何不安全的内容；该保证的可信计算基（trusted computing base, TCB）是小型验证器加上运行时环境，而非庞大的不可信库。而且边界是细粒度的：每个沙箱化的库都有自己的 `LFIBox`。

**相对于独立进程，你放弃了什么。** 进程边界是一种粗粒度但非常易于理解的屏障：独立的地址空间、独立的凭据、由内核强制执行，并且能防御超出内存安全漏洞的范围。LFI 的保证范围更窄——它仅保证内存安全和控制流约束，由*同一*地址空间中的已验证代码强制执行。它本身无法阻止侧信道泄漏，其正确性依赖于验证器对每条指令形式的判断无误。这正是平台将 LFI 编解码器建模为 `SECURITY_MODEL_MEMORY_SAFE`，而非等同于 `SECURITY_MODEL_SANDBOXED`（`frameworks/av/media/libmedia/MediaCodecInfo.cpp:199`）的原因：两者是不同的保证，以不同模型的形式呈现给调用者。

**为什么在版本 17 中其范围有意保持很小。** 源码中的多个信号表明这是“全新且受限的”：LFI 在 Soong 中仅支持 arm64 设备（`build/soong/cc/lfi.go:79`），`system_lfi_defaults` 仅对 `com.android.media.swcodec` 开放 `apex_available`（`system/lfi/Android.bp:39-41`），整个运行时路径位于 `in_process_sw_codec_lfi` aconfig 标志之后（`frameworks/av/media/aconfig/codec_fwk.aconfig:153`），较弱的仅存储模式（stores-only）和 RLBox 模式会被解析，但被拒绝为“尚未支持”（`build/soong/cc/lfi.go:88-91`）。首个使用者是单个音频解码器。这是引入新隔离原语的保守方式：先在单个受限且可被攻击者触达的组件（软件编解码器，媒体 CVE 的历史源头）上证明其有效性，然后才扩大范围。

诚实的总结是：LFI 并非进程隔离的替代品；它是一种更轻量的第二种工具，在整体额外进程代价过高的情况下，为不可信的原生代码提供内存安全，并由一个携带保证的小型已验证 TCB 来承载。
## 43.6 动手尝试

以下命令用于检查 Android 17 源码树和运行中设备上的 LFI 集成情况。请从 `android17-release` 检出的根目录执行源码树命令。

- 查看树内胶水代码及其三个组成部分：

  ```bash
  ls system/lfi system/lfi/boxrt system/lfi/allocator system/lfi/relocator
  cat system/lfi/README.md
  ```

- 阅读每个沙箱化库所继承的 `cc_defaults`：

  ```bash
  sed -n '/cc_defaults/,/^}/p' system/lfi/Android.bp
  ```

- 在 Soong 中查找 LFI 工具链的连接以及每个模块的 opt-in 机制：

  ```bash
  grep -rn "Lfi()\|registerLFIToolchainFactory" build/soong/cc/config/
  sed -n '37,43p' build/soong/cc/config/arm64_lfi_device.go
  sed -n '39,97p' build/soong/cc/lfi.go
  ```

- 定位功能标志及其两个读取位置：

  ```bash
  grep -n -A4 "in_process_sw_codec_lfi" frameworks/av/media/aconfig/codec_fwk.aconfig
  grep -rn "in_process_sw_codec_lfi" frameworks/av/media/libmedia frameworks/av/media/codec2/hal/client
  ```

- 阅读 Opus 解码器中的沙箱接口（init, alloc, map, `LFI_CALL`）：

  ```bash
  grep -n "libopus_lfi_bin_box\|LFI_CALL\|SandboxInitializer" \
      frameworks/av/media/module/libapexcodecs/C2ApexOpusDec.cpp
  ```

- 检查外部验证器和运行时契约（仅集成部分）：

  ```bash
  sed -n '1,54p' external/lfi/lfi-verifier/src/include/lfiv.h
  sed -n '16,28p' external/lfi/lfi-runtime/core/include/lfi_core.h
  ```

- 在运行中的 Android 17 设备上，检查编解码器是否报告了新的内存安全安全模型以及标志是否已设置：

  ```bash
  adb shell cmd media.codec list 2>/dev/null | grep -i secur
  adb shell device_config get codec_fwk in_process_sw_codec_lfi
  ```
## 总结

- **LFI（Library Fault Isolation，库故障隔离）是对不受信任原生代码的软件故障隔离。** 它通过经过验证的机器码将库的内存访问和控制流限制在宿主进程的保留区域内，从而在不使用独立进程的情况下提供内存安全边界。Android 17 将其作为第二种更轻量的隔离原语引入，与传统的独立进程沙箱并存。
- **威胁模型是内存安全，而非完整进程隔离。** 保护对象是宿主进程；攻击者是一个畸形的比特流，破坏不受信任的 C 解码器。平台通过将 LFI 编解码器报告为 `SECURITY_MODEL_MEMORY_SAFE`（独立于独立进程的 `SECURITY_MODEL_SANDBOXED`）来体现这一区别。
- **验证器、运行时和绑定分布在两个代码树中。** `external/lfi` 包含了工具链——`lfi-verifier`（可信根，拒绝不安全指令）、`lfi-runtime`/`liblfi`（保留/映射沙箱并处理宿主调用）、`lfi-bind`（生成 init + `LFI_CALL` 跳板）、`rlbox`/`rlbox-lfi`（更高级的 API，尚未使用）以及 `disarm`/`fadec` 解码器。`system/lfi` 添加了沙箱内的胶水代码：`boxrt`、自旋锁 `allocator`（分配器）和静态 PIE `relocator`（重定位器）。
- **Soong 拥有 LFI 交叉工具链。** `aarch64_lfi` 的 clang 三元组驱动重写过程；模块通过 `lfi_supported`/`lfi: { enabled }` 选择加入；转换变异器（transition mutator）重新编译整个静态依赖闭包（因此有 `libc_lfi`/`libm_lfi`）；`system_lfi_defaults` 封装了通用设置，作用域限定于 swcodec APEX 和 arm64。
- **首个使用者是沙箱化的软件 Opus 解码器。** `libapexcodecs` 是 C ABI 边界；`ApexCodec_GetMapFn`/`GetUnmapFn` 在沙箱内映射缓冲区；`C2ApexOpusDec` 初始化沙箱一次，从沙箱分配和映射内存，并仅通过 `LFI_CALL` 跳板调用 `libopus`——所有这些都由 `in_process_sw_codec_lfi` 标志控制。
- **取舍在于以更低成本换取更窄的保证。** LFI 通过一个小的已验证可信计算基（TCB）实现进程内内存安全，但它无法替代独立进程通过内核强加的粗粒度屏障；Android 17 特意将其范围限制在一个解码器之后的一个标志下。

### 关键源文件参考

| 文件 | 用途 |
|------|------|
| `system/lfi/README.md` | 描述树内胶水代码：`boxrt`、`allocator`、`relocator` |
| `system/lfi/Android.bp` | `system_lfi_defaults` cc_defaults（arm64、nocrt、仅 swcodec） |
| `system/lfi/boxrt/boxrt_minimal.c` | 沙箱内运行时存根（`abort`、`lfi_brk`、`_lfi_ret`） |
| `system/lfi/allocator/alloc.c` | 沙箱堆的线程安全自旋锁分配器 |
| `system/lfi/relocator/relocate.c` | 沙箱镜像的静态 PIE 重定位加载器 |
| `external/lfi/lfi-verifier/src/include/lfiv.h` | 验证器 API：`lfiv_verify_arm64/x64/riscv64`，沙箱类型 |
| `external/lfi/lfi-runtime/core/include/lfi_core.h` | 运行时模型：`LFIEngine`、`LFIBox`、`LFIContext`、`LFIOptions` |
| `external/lfi/lfi-bind/README.md` | 跳板/初始化生成器；沙箱化库工作流 |
| `external/lfi/rlbox-lfi/README.md` | 集成 LFI 后端的 RLBox API |
| `build/soong/cc/lfi.go` | `lfi_supported`/`lfi.enabled` 属性，转换变异器 |
| `build/soong/cc/config/arm64_lfi_device.go` | arm64 LFI 工具链（`aarch64_lfi` clang 三元组） |
| `build/soong/cc/config/toolchain.go` | 工具链 `Lfi()` 选择与工厂注册 |
| `bionic/libc/Android.bp` / `bionic/libm/Android.bp` | `libc_lfi` / `libm_lfi` LFI 构建的 C/数学库 |
| `frameworks/av/media/aconfig/codec_fwk.aconfig` | `in_process_sw_codec_lfi` 功能标志 |
| `frameworks/av/media/module/libapexcodecs/include/apex/ApexCodecs.h` | C ABI 边界；用于 LFI 的 `ApexCodec_GetMapFn`/`GetUnmapFn` |
| `frameworks/av/media/module/libapexcodecs/C2ApexOpusDec.cpp` | 沙箱化 Opus 解码器：初始化、分配、映射、`LFI_CALL` |
| `frameworks/av/media/libmedia/MediaCodecInfo.cpp` | `getSecurityModel()` -> `SECURITY_MODEL_MEMORY_SAFE` |
| `frameworks/av/media/codec2/hal/client/client.cpp` | 标志开关，切换到沙箱感知的缓冲区映射 |