# 第66章：在 Android 上运行 Windows 游戏

现代 Android 手机搭载的 ARM64 GPU 性能足以运行桌面 PC 游戏，但这些游戏本身是 x86-64 Windows 二进制文件，依赖 Win32 API、Wine 底层的 glibc 风格 Linux 内核 ABI，以及桌面图形驱动程序。在标准未 Root 的 Android 设备上，这些都不存在。像 **GameNative** 及其构建的运行时 **Winlator** 这样的项目，完全在用户空间弥合了这一鸿沟：无需 Root、无需内核补丁、无需自定义 ROM。它们堆叠了一系列转换层，每一层解决一个阻抗不匹配（impedance mismatch）的部分，并运行在本书其余章节剖析过的同一套 AOSP 内部机制之上。

本章以 GameNative 为典型案例，自上而下遍历整个技术栈：Android 应用、部署在 APK 内的 glibc 根文件系统、`bionic`/glibc 边界及其跨越的重定向、x86-64 到 AArch64 的转换器（**FEX** 和 **Box64**）、作为 Windows API 层的 **Wine**、直达真实 Adreno GPU 的 Direct3D 到 Vulkan 图形链，以及最终以 **AAudio** 结束的音频路径。每一层都是一项独立的技术，因此有其自身的架构、设计原理及与前面所述的 Android 内部机制的连接映射。

关于源码引用的说明。Android 接口点引用自 AOSP 树，并附有文件路径和行号，与本书其他部分完全一致。转换栈项目（GameNative、Winlator、Wine、FEX、Box64）是外部仓库，更新迭代较快，因此仅标注仓库相对路径，不带行号，否则行号在出版前就会过时。

---
## 66.1 问题与分层结构（The Problem and the Layer Cake）

### 66.1.1 两个正交的转换（Two Orthogonal Translations）

在 ARM 手机上运行 Windows 游戏并非一个单一问题，而是两个互不相关且容易混淆的问题：

1. **指令集转换（Instruction-set translation）。** 游戏本身是一串 x86-64 机器指令流。ARM64 的 CPU 无法直接执行它们。必须有某种方法将 x86-64 翻译为 AArch64，可以是提前翻译（ahead-of-time）或即时翻译（just-in-time）。这是 **FEX** 或 **Box64** 的工作，属于*纯 CPU 模拟*：它不关心 Windows、文件或套接字，只关心操作码、寄存器和标志位。

2. **API 和 ABI 转换（API and ABI translation）。** 游戏调用 Windows API 函数，例如 `CreateFileW`、`NtUserCreateWindowEx`、`D3D11CreateDevice`。这些函数在 Linux 上并不存在。因此必须在 POSIX/Linux 内核之上实现 Windows API。这是 **Wine** 的工作，并且它*不是*模拟器：它完全不包含指令转换，仅通过原生代码重新实现 Windows 行为。

将这两项职责分离是整个技术栈中最重要的架构思想。整个系统的性能取决于尽可能少地模拟——理想情况下只模拟游戏自身的代码，而让 Wine、图形驱动和音频服务器以原生 ARM64 方式运行。我们将反复回到这个主题，因为最新的设计（第 66.5.8 节介绍的 ARM64EC）正是为了将“被模拟”的盒子缩小到只剩游戏本身。

### 66.1.2 整体技术栈一览（The Full Stack at a Glance）

从顶层的 Windows 游戏到底层的 Android 内核，各层结构如下。

#### 图：Android 上 Windows 游戏转换技术栈（Diagram: the Windows-game translation stack on Android）

```mermaid
graph TD
    GAME["Windows game<br/>x86-64 PE binary"]
    subgraph Guest["Guest world: rootfs in app storage"]
        DXVK["DXVK / VKD3D-Proton<br/>(Direct3D to Vulkan)"]
        WINE["Wine / Proton<br/>(Win32 + NT API)"]
        EMU["FEX / Box64<br/>(x86-64 to AArch64 JIT)"]
    end
    subgraph App["GameNative app process (Android bionic)"]
        XSERVER["In-app X server<br/>+ Vortek renderer"]
        PULSE["PulseAudio server"]
        STORE["Steam / Epic / GOG client<br/>(Pluvia lineage)"]
    end
    subgraph AOSP["Android platform"]
        VKLOADER["Vulkan loader<br/>libvulkan"]
        AAUDIO["AAudio / AudioTrack"]
        SURFACE["ANativeWindow / SurfaceFlinger"]
        DRIVER["Adreno Vulkan driver"]
    end

    GAME --> WINE
    GAME -.->|"D3D calls"| DXVK
    DXVK -->|"Vulkan"| XSERVER
    WINE --> EMU
    WINE -.->|"WASAPI audio"| PULSE
    XSERVER --> VKLOADER
    VKLOADER --> DRIVER
    XSERVER --> SURFACE
    PULSE --> AAUDIO
    STORE -->|"installs game"| GAME
```

将其视为三个带区。**客户（guest）** 带区是一个运行于普通 Android 应用私有存储空间内的 Linux x86-64 环境。**应用（app）** 带区是原生 ARM64 Android 代码：接收游戏帧的应用内 X 服务器、接收游戏音频的 PulseAudio 服务器，以及下载游戏的前端商店客户端。**平台（platform）** 带区则是普通的 AOSP：第 13 章的 Vulkan 加载器和 `ANativeWindow`，第 15 章的 AAudio，以及第 24 章的 SurfaceFlinger 合成器。

关键之处在于，图中虚线表示的 Direct3D 和音频箭头*尽早离开*了模拟器。游戏的 D3D 调用被交给 DXVK（在快速配置中，它作为原生 ARM64 代码运行并输出 Vulkan），因此繁重的图形转换本身并未被模拟。音频也是如此。只有实线箭头（从游戏到 Wine，以及从 Wine 到模拟器）代表 JIT 必须真正翻译的 x86-64 代码。

### 66.1.3 无 Root、无内核修改（No Root, No Kernel Changes）

客户带区中的所有代码都仅具有普通已安装应用的权限。没有 `su`、没有 `insmod`、没有 SELinux 策略更改，也没有对系统映像的修改。这一约束使得这些应用可以在锁定引导加载程序的设备上从商店安装，同时也迫使本章大部分工程技术上的巧妙设计。桌面 Wine 可以 `chroot` 到根文件系统、挂载文件系统，并直接 `dlopen` 系统的 glibc GPU 驱动程序。Android 应用无法做到这些。每个缺失的能力都由一个用户态替代方案弥补：

| 桌面能力 | 未 root 的 Android 上禁止的操作 | 用户态替代方案 |
|----------|-------------------------------|----------------|
| `chroot` 到根文件系统 | 需要 `CAP_SYS_ADMIN` 权限 | **PRoot**（通过 ptrace 重写路径） |
| 挂载根文件系统映像 | 需要 root 权限 | 解压到应用私有存储 |
| System V 共享内存 | 受内核限制 | 基于 ashmem/`memfd` 的垫片（shim） |
| `dlopen` glibc GPU 驱动 | 驱动是 `bionic` 库 | 通过 IPC 连接原生渲染器，或使用 thunks |
| 运行系统 PulseAudio | 无法访问系统守护进程 | 在应用中捆绑一个 PulseAudio 服务器 |

### 66.1.4 AOSP 术语下的未 root 应用约束（The Unrooted-App Constraints in AOSP Terms）

三个 AOSP 机制决定了技术栈的可行与不可行之处，这些机制均在之前的章节中介绍过。

**链接器命名空间（Linker namespaces，第 7 章）。** 应用的原生库在隔离的链接器命名空间中被加载，因此它们无法访问任意的系统库。控制此行为的公共 `android_dlopen_ext` 标志位于 `bionic/libc/include/android/dlext.h`；`ANDROID_DLEXT_USE_NAMESPACE`（`bionic/libc/include/android/dlext.h:115`）允许调用方选择库加载到的命名空间，而 `ANDROID_DLEXT_USE_LIBRARY_FD`（`bionic/libc/include/android/dlext.h:80`）允许从文件描述符直接加载库，例如从 APK 内未压缩存储的 `.so` 文件。Vulkan 加载器本身在打开设备驱动时使用了命名空间标志，我们将在第 66.7.4 节看到这一点。

**W^X 强制（W^X enforcement，第 7 章）。** JIT 必须写入机器代码然后执行它。自 API 26 起，动态链接器拒绝加载任何同时可写且可执行的 ELF 段；`bionic/linker/linker_phdr.cpp:1057` 输出 `"has load segments that are both writable and executable"` 诊断信息，而 `bionic/linker/linker_phdr.cpp:1061` 记录 `W+E load segments` 警告。因此，像 FEX 或 Box64 这样的翻译器不能将页面映射为 `PROT_WRITE | PROT_EXEC`；它必须将 JIT 页面映射为可写、填充内容，然后通过 `mprotect` 切换为可执行，遵守平台对应用进程强制执行的“写后执行”（write-xor-execute）规则。

**应用数据执行限制（App-data execution limits）。** 在较新的 Android 上，从应用可写数据目录执行二进制文件受到越来越多的限制。翻译技术栈必须通过其控制的加载器（PRoot 或重定向库）来运行客户的可执行文件，而不是将应用数据目录下的路径交给内核并直接调用 `execve`。这是 GameNative 专有的 `libredirect.so` 的任务之一，详见第 66.4.4 节。
## 66.2 GameNative：集成应用

GameNative 是一款在本地运行 Windows PC 游戏的 Android 应用，内置了 Steam、Epic Games Store、GOG 和 Amazon Games 的商店集成。它是全栈最完整的公开示例，因此成为本章的核心。它采用 GPL-3.0 许可，包名为 `app.gamenative`。

### 66.2.1 血统：Pluvia 与 Winlator 的嫁接

GameNative 最好被理解为两个上游代码库的嫁接，而非单一分支：

1. **应用和 Steam 客户端层来自 Pluvia**，一个轻量级的非官方 Android Steam 客户端。其痕迹在源码中清晰可见：`Application` 子类为 `PluviaApp.kt`，Room 数据库为 `PluviaDatabase.kt`，Steam 连接使用了 **JavaSteam** 库。Pluvia 提供了账户登录、库视图和 SteamPipe 仓库下载器。

2. **运行时和兼容层来自 Winlator**。整个 `com.winlator.*` Java 树被 vendored 到 `app/src/main/java/com/winlator/` 下，包含子包 `container`、`core`、`xserver`、`xenvironment`、`winhandler`、`box86_64`、`fexcore`、`inputcontrols` 和 `renderer`。位于 `app/src/main/cpp/winlator/` 的原生端也来自 Winlator。

因此，从代码来源角度，GameNative 就是 **Pluvia（商店前端应用）加上 Winlator（Wine 和模拟运行时）**，统一在 GameNative 的 GPL-3.0 Kotlin 层之下。那些简单称之为 "Winlator 的分支" 的流行解读，忽略了这个双源结构；准确的表述如上所述，本章其余部分将依赖 Winlator 部分，即实际运行游戏的部分。

### 66.2.2 应用架构

面向 Android 的一侧是 Kotlin，采用 Jetpack Compose 界面和 Dagger Hilt 依赖注入。与我们相关的有三个部分：

- **`SteamService`**（一个前台 `Service`）拥有 Steam 会话；针对 Epic、GOG 和 Amazon 的每个商店服务与之并存。
- **`XServerScreen`** 是游戏渲染到的全屏 Compose 表面，由 `XServerViewModel` 驱动。在这里，应用内 X 服务器、音频服务器和图形渲染器被启动。
- **Vendored 的 Winlator 运行时** 执行实际的容器、根文件系统、Wine 和模拟器工作，由 `com.winlator.xenvironment` 包协调。

### 66.2.3 容器模型

**容器** 是单个游戏隔离的 Windows 环境：一个 Wine prefix 及其配置（图形驱动、模拟器、音频驱动、DLL 覆盖、环境变量）。类 `com.winlator.container.Container` 和 `ContainerManager` 定义并管理它们，其默认值最清晰地陈述了 "GameNative 栈" 的实际内容。来自 `app/src/main/java/com/winlator/container/Container.java`：

```java
// GameNative: app/src/main/java/com/winlator/container/Container.java
public static final String DEFAULT_EMULATOR        = "FEXCore";
public static final String DEFAULT_AUDIO_DRIVER    = "pulseaudio";
public static final String DEFAULT_DXWRAPPER       = "dxvk";
// graphics driver default resolves to "vortek"
```

固定组件版本位于 `app/src/main/java/com/winlator/core/DefaultVersion.java` 中：Box64、Box86、FEXCore 构建号、Turnip（Mesa Adreno Vulkan 驱动）、DXVK、VKD3D 等。默认 Wine 记录在 `WineInfo.java` 中。阅读这两个文件就能一目了然地看出整个默认管线，这就是为什么本章末尾的 "试试看" 练习就是去阅读它们。

### 66.2.4 默认栈

综合容器默认值，一个新创建的 GameNative 容器运行：

- **Wine / Proton** 以 **ARM64EC** 配置作为 Windows API 层（66.6），**FEXCore** 转换游戏的 x86-64 代码，WoW64 辅助转换任何 32 位代码（66.5.8）。
- **DXVK** 将 Direct3D 9/10/11 转换为 Vulkan，**VKD3D-Proton** 用于 Direct3D 12（66.7.2）。
- **Vortek** 作为到达设备 Adreno 驱动的 Vulkan 路径（66.7.3），**Turnip（Mesa）** 作为备选。
- **PulseAudio** 作为音频服务器（66.8）。

Box64 结合经典 glibc 启动路径也被捆绑，作为非 ARM64EC Wine 构建的替代路线；该路径由不同的启动器组件选择（66.5.6）。

### 66.2.5 打包：组件如何到达设备

GameNative 通过三种不同的交付机制，在一个应用内包含大量预构建的原生软件。

1. **Android 进程原生库** 以 `jniLibs/arm64-v8a/` 形式提供，由平台包管理器解压到应用的 `nativeLibraryDir`。这些是加载到 **Android（bionic）** 进程的库：PulseAudio 服务器库（`libpulse.so` 等）、原生图形渲染器（`libvortekrenderer.so`、`libvirglrenderer.so`）和应用内 X 服务器（`libwinlator.so`），以及专有库 `libsteambootstrap.so`。

2. **Guest 组件** 以 `assets/` 中的压缩 tar 归档（Zstandard `.tzst` 和 xz `.txz`）形式提供，并在运行时由 `com.winlator.core.TarCompressorUtils` 解压到根文件系统。Wine、FEX、Box64、DXVK、VKD3D、Vulkan 驱动和 Windows DLL 组件都以此方式到达。解压后，它们的 ELF 解释器和 RPATH 会通过 vendored 的 `patchelf` 进行修补。

3. **大体积或可选负载** 按需下载。Ubuntu 根文件系统作为一个独立的 Android **动态功能模块**（`ubuntufs/`，`dist:on-demand`）提供，图形驱动、额外的 DXVK 构建和 Proton 容器模式则根据 `assets/*_download.json` 清单从 GameNative 的下载服务器获取。这样保持了基础 APK 的可安装性，而数 GB 的 Linux 用户空间只在首次运行游戏时才到达。

### 66.2.6 端到端启动序列

#### 图表：在 GameNative 中启动一个游戏

```mermaid
sequenceDiagram
    participant U as User
    participant SS as SteamService
    participant CM as ContainerManager
    participant IFS as ImageFsInstaller
    participant XE as XEnvironment
    participant PL as ProgramLauncher
    participant W as Wine + FEX
    participant GPU as Vortek + Adreno

    U->>SS: Pick game, Play
    SS->>SS: Authenticate, download depot
    SS->>CM: Open or create container
    CM->>IFS: Ensure rootfs (imagefs) installed
    IFS-->>CM: Wine + components extracted
    CM->>XE: Bring up environment components
    XE->>XE: Start X server, PulseAudio, Vortek
    XE->>PL: Launch guest program
    PL->>W: PRoot or bionic exec into Wine
    W->>W: Load game PE, start emulating x86-64
    W->>GPU: D3D to Vulkan frames
    GPU-->>U: Composited to the app Surface
```

`XEnvironment` 对象持有一个有序的 **组件** 列表，每个组件是 `com.winlator.xenvironment.components` 中的一个类，负责启动一个子系统：X 服务器、`PulseAudioComponent`、图形渲染器（`VortekRendererComponent` 或 VirGL 渲染器）、System V 共享内存组件，以及最终的程序启动器组件，它在模拟器下生成 Wine。启动器要么是 `BionicProgramLauncherComponent`（默认 ARM64EC/FEX 路径），要么是 `GuestProgramLauncherComponent`（经典 glibc/Box64 路径）。

### 66.2.7 许可与 GPL 聚合问题

GameNative 是 GPL-3.0 许可，vendored 的 Winlator 代码也是如此。大多数捆绑的运行时带有各自的上游许可，多数是宽松或 LGPL 许可：Wine 和 PulseAudio 是 LGPL-2.1，Mesa（Turnip、Zink）主要是 MIT，DXVK 是 zlib 许可，Box64 和 FEX 是 MIT/BSD 风格。项目的 `THIRD_PARTY_NOTICES` 文件为 copyleft 组件提供了全面的源代码书面要约。

两个组件故意闭源，这是法律上有趣的部分：

- **`libredirect.so`**（以 `assets/redirect.tzst` 形式提供）仅通过 `LD_PRELOAD` 加载到 Wine/Proton 子进程中，从未进入 Android 应用自身的地址空间。它重写遗留的包标识符，并将进程启动适配到 Android 较新的从数据目录执行限制。
- **`libsteambootstrap.so`** 是一个 JNI 垫片，驱动一个真正的进程内 Steam 客户端，用于成就、云存档和覆盖层。

维护者声称这些作为独立的程序/子进程运行，仅通过操作系统接口通信，因此根据 GPL-3.0 第 5 节属于单纯的聚合，而非 GPL 应用的衍生作品。这是项目的论点，而非已裁定的事实；在 GPL-3.0 应用旁提供闭源的 `LD_PRELOAD` 和 JNI 垫片是否能经得起审查，是一个真正的、尚未解决的 GPL 问题。该应用在没有这两个库的情况下也能构建和运行，只是兼容性降低，这也是维护者可分离性论点的一部分。

---
## 66.3 rootfs（根文件系统）：应用内部的 glibc Linux 用户空间

### 66.3.1 rootfs 包含什么

Wine、模拟器的访客库以及游戏都期望一个按常规方式布局的 Linux 文件系统，包含 `/usr/lib`、`/bin`、`ld-linux` 动态加载器，最重要的是 **glibc** C 库。Android 不向应用提供这些内容；它提供的是 `bionic` 和一个应用私有数据目录。因此，该栈会附送一个完整的小型 Linux 发行版（历史上在 Winlator 中称为 **imagefs**），并将其解压到应用的私有存储中。

rootfs 基于 **Ubuntu**（原始 Winlator 使用 Focal Fossa 20.04）。其中包含 glibc 用户空间、位于 `/opt` 下的 Wine 安装目录，以及位于 `/home/xuser/.wine` 的每个容器的 **Wine prefix（Wine 前缀）**。路径常量定义在 `com.winlator.xenvironment.ImageFs` 中。

### 66.3.2 分发与解压

用户空间以压缩形式分发，首次使用时解压，永远不会被挂载（应用无法挂载）。相关代码是 `ImageFsInstaller`，它将 Wine 压缩包解压到 `<rootfs>/opt/<ver>` 中；以及 `TarCompressorUtils`，它处理 GameNative 使用的 Zstandard `.tzst` 和 xz `.txz` 两种格式。解压后，ELF 二进制文件通过 `patchelf` 修复，使其解释器和库搜索路径指向 rootfs 内部，而不是指向一个不存在的系统。

rootfs 的大小正是它作为按需动态功能模块（66.2.5）交付的原因：一个完整的 Ubuntu 加 Wine 用户空间体积可达数百兆字节到数吉字节，远大于基础 APK 所能容纳的大小。

### 66.3.3 进入 rootfs：PRoot

在桌面环境中，可以 `chroot` 进入 rootfs。但未 root 的应用无法做到。经典的 Winlator 方案是 **PRoot**，它是一个完全基于 Linux `ptrace` 系统调用的用户空间 `chroot` 与绑定挂载（bind-mount）重新实现。

PRoot 将访客程序作为被跟踪的子进程启动。每当子进程执行一个涉及路径名的系统调用时，PRoot 会在内核边界拦截它，*重写被跟踪者内存中的路径字符串*，例如将 `/usr/lib/...` 改写为 `<应用数据>/imagefs/usr/lib/...`，然后让内核继续执行。访客程序认为自己运行在 `/` 根目录下，而实际上每个路径都在运行时被重新映射。同样的技巧在 `execve` 时也会重复应用，以确保子进程保持受限。绑定挂载（如 `--bind=/dev` 和 `--bind=/proc`）也通过重写相关前缀以相同方式实现。

#### 图示：PRoot 如何通过 ptrace 重映射访客路径

```mermaid
sequenceDiagram
    participant G as Guest (Wine/box64)
    participant K as Linux kernel
    participant P as PRoot tracer

    G->>K: openat(AT_FDCWD, "/usr/lib/libc.so")
    K-->>P: ptrace stop (syscall-enter)
    P->>P: Rewrite path to<br/>/data/.../imagefs/usr/lib/libc.so
    P->>K: ptrace continue
    K-->>G: fd for the real file in app storage
```

代价是无 root 运行的门票：每个携带路径的系统调用都需要一次 `ptrace` 的停止-继续往返，进入 PRoot 进程。这个开销是较新的 **bionic** 设计方案（66.3.6）试图完全消除 PRoot 的主要原因。

### 66.3.4 glibc 与 bionic 的核心不匹配

rootfs 为 Wine 提供了一个 glibc 世界，这正是 Wine 所需要的。但这造成了整个栈的核心问题：**进程现在包含 glibc，而每个原生 Android 库（包括 GPU 驱动）都是针对 `bionic` 构建的。** 你不能简单地将一个 `bionic` 的 `.so` 通过 `dlopen` 加载到 glibc 进程中。这两个 C 库在线程本地存储布局、动态加载器的内部结构、`errno`、`pthread_t`、栈金丝雀等关键部分不一致。将一个 libc 的共享对象加载到另一个 libc 的进程中会导致状态损坏和崩溃。

这正是 “bionic 重定向”（bionic redirections）要解决的问题，并且它足够重要，值得单独一节（66.4）来讨论。目前，请注意两种答案的形态：要么保留 glibc 世界，并通过**进程间通信**而非链接来访问 Android 服务（PulseAudio 服务器、Vortek 渲染器和 SysV-SHM 服务器都是通过套接字通信的独立端点）；要么放弃 glibc，直接在 `bionic` 上运行 Wine（较新的分支）。

### 66.3.5 基于 ashmem 的 System V 共享内存

bionic 重定向最清晰的具体例子是 System V 共享内存。X11、DXVK 和其他组件使用 `shmget`/`shmat` 在进程间共享大数据缓冲区。Android 的内核限制了 System V SHM 接口。因此，Winlator 的 glibc rootfs 携带了一个**打过补丁的 glibc**，其中的 `shmget`/`shmat`/`shmdt` 系列函数被重新实现为基于 Android 的匿名共享内存，并通过 Android 端的一个小型服务器（`com.winlator.sysvshm`）进行中介。

在 Android 端，原生的基元是 `ASharedMemory_create`（`frameworks/native/include/android/sharedmem.h:78`），这是一个 NDK 入口点，返回一个匿名、引用计数的共享内存区域的文件描述符。底层由 `memfd_create`（`bionic/libc/include/sys/mman.h:183`，API 30 及以上可用）或较旧的 ashmem 驱动支持。这种重定向将访客内部的 System V `shmget` 调用转换为主机上的 `ASharedMemory` 风格的文件描述符，并通过套接字传回。访客继续使用它编写时所用的 System V 接口；主机则用内核实际允许的 Android 基元来满足请求。

### 66.3.6 bionic-Wine 替代方案

最新的 Winlator 分支以及 GameNative 的默认路径则选择另一条路：为 **`bionic`** 构建 Wine，并丢弃 PRoot。如果 Wine 本身运行在 `bionic` 上，则与 Android GPU 驱动之间就不存在 libc 不匹配，也没有每次系统调用的 `ptrace` 开销。代价是，Wine 原先依赖 glibc 的一切现在都必须在 `bionic` 上提供，这就是为什么这条路径依赖 ARM64EC Wine 构建（66.5.8）和一组重定向库，这些库修复路径和行为差异以取代 PRoot。我们接下来会讨论这些内容。
## 66.4 Bionic 重定向与 libc 边界

「Bionic 重定向」是一个总称，指的是让基于 glibc 风格的 Linux 软件栈与基于 `bionic` 构建的 Android 系统协同工作的技术。这个短语下隐藏着几个不同的问题，它们各有对应的解决方案。

### 66.4.1 为什么两个 libc 不能共享一个进程

精确地重申核心约束，因为其余一切皆源于此：单个 Linux 进程只有一个动态加载器和一个 C 库，该库提供加载器的内部状态、TLS 块、`malloc` 以及系统调用封装。glibc 和 `bionic` 是不同实现，内部布局不兼容。一个 glibc 进程的线程拥有 glibc 的 `pthread` 结构和 glibc 的 TLS 模型；而一个针对 `bionic` 偏移量查找其线程控制块的 `bionic` `.so` 将会读到垃圾数据。没有任何标志能让两者共存。它们之间的边界必须通过*某种*不需要链接的机制来跨越，而在这个栈中恰好有三种这样的机制：进程间通信、ABI 转换（thunking），或者为整个进程选择一个 libc。

### 66.4.2 链接器命名空间与 dlext

即使栈确实运行原生 `bionic` 代码，它也受第 7 章所述的链接器命名空间隔离的约束。应用原生库加载到一个受限的命名空间中，该命名空间无法看到大多数系统库。驱动加载路径使用带有 `ANDROID_DLEXT_USE_NAMESPACE` 的 `android_dlopen_ext`（`bionic/libc/include/android/dlext.h:115`）来定位到特定命名空间，而诸如 **adrenotools** 之类的自定义驱动加载器（用于侧载比设备出厂版本更新的 Turnip 构建）恰好依赖这一机制，将选定的 `.so` 加载到能够访问 GPU 内核接口的命名空间中。`ANDROID_DLEXT_USE_LIBRARY_FD` 标志（`bionic/libc/include/android/dlext.h:80`）是其配套选项，用于直接从文件描述符加载驱动程序。

### 66.4.3 W^X 与 JIT

转译器（translators）是 JIT（即时编译器），而 JIT 必须遵守平台强制的写-异或-执行规则（66.1.4）。Android 上每个转译器遵循的模式是：映射一个 `PROT_READ | PROT_WRITE` 的代码缓冲区，向其中写入 AArch64 指令，清除该范围的指令缓存，然后通过 `mprotect` 将其改为 `PROT_READ | PROT_EXEC`，最后跳转执行。一个页面永远不会同时可写和可执行，这满足了链接器禁止 W+E 的要求（`bionic/linker/linker_phdr.cpp:1057`）。在那些进一步限制从应用数据区域执行代码的设备和 Android 版本上，转译器必须将其代码页分配为自己拥有的匿名内存，而不是从数据目录映射文件。

### 66.4.4 路径重定向：PRoot 与 libredirect

PRoot（66.3.3）是路径重定向的一种形式：使用 `ptrace` 重写内核 ABI 中的路径。它通用但缓慢。Bionic 路径则通过一个预加载库——GameNative 的 `libredirect.so`，通过 `LD_PRELOAD` 注入到 Wine 子进程中来取代它。该库不会通过 `ptrace` 捕获每个系统调用，而是拦截那些接受路径的 libc 函数，并在进程内部重写其参数，无需跟踪器的往返。它还调整进程启动以适应最近 Android 对从应用数据目录执行代码的限制，替代了未 root 应用不允许使用的内核机制。其权衡在于用通用性换取速度：预加载库只捕获通过它拦截的函数所发出的调用，而 PRoot 捕获内核边界上的所有调用，但预加载方法避免了在每个系统调用上的 `ptrace` 开销，而这正是 PRoot 开销的主要来源。

### 66.4.5 IPC 逃逸出口

最稳健的重定向方式是根本不在进程内跨越 libc 边界。该栈的三个服务存在于 Android（`bionic`）一侧，作为独立的端点运行，并通过 Unix 域套接字从客户机（guest）访问：

- **PulseAudio 服务器**，客户机的 Wine 音频后端像普通 PulseAudio 客户端一样连接它（66.8）；
- **Vortek Vulkan 渲染器**，客户机仅持有一个瘦的 Vulkan ICD（安装描述符），该 ICD 将命令序列化后通过套接字发送到原生渲染器（66.7.3）；
- **System V SHM 服务器**（66.3.5）。

由于边界是套接字，两侧可以使用不同的 C 库、不同的指令集和不同的内存模型，这一切都无关紧要：唯一的约定是线路协议。这与 Binder 能够在不同运行时的进程之间工作（第 9 章）是同样的原因。它需要一次序列化步骤和一次拷贝，但完全绕开了 libc 问题，这就是为什么那些性能关键但不极热的路径（音频、命令提交）以这种方式构建，而真正极热的路径（CPU 转译）则不然。
## 66.5 FEX 与 Box64：将 x86-64 翻译为 AArch64

这一层负责 66.1.1 中实际指令集仿真。两个项目占据主导地位，GameNative 两者都内置：**FEX**（默认，通过其 FEXCore 引擎）和 **Box64**。它们用相反的哲学解决同一个问题，理解二者的差异就能解释用户遇到的大部分兼容性与速度的权衡。本章补充第 19 章，后者介绍了 Android *自身* 的进程内二进制翻译器，它们接入 Native Bridge：**Berberis**——AOSP 翻译器，在 x86_64 设备上运行 riscv64 应用代码（其 CPU 仿真核心在 Android 17 中合并到 `frameworks/libs/binary_translation/cpu_emulation/`），以及历史上闭源的 **Houdini**，它在 Intel x86 上运行 ARM 应用代码。两者都在 ART 下运行 *guest Android APK* 原生代码，方向与这里 x86-64-on-AArch64 的问题相反，并且都不涉及本堆栈。FEX 和 Box64 是将相同的 dynarec 理念应用于整个 Linux/Windows x86-64 *程序*：它们在普通应用进程中运行，而不是作为 Native Bridge 插件，并且将 x86-64 翻译为 AArch64，这是 AOSP 内置翻译器未覆盖的方向。

### 66.5.1 动态重编译器做什么

动态重编译器（dynamic recompiler，简称 dynarec）是一种针对外来机器代码的 JIT。它读取一块 x86-64 指令，将其一次性翻译为 AArch64 指令，缓存结果，每当客户机再次到达该地址时，跳转到缓存的翻译。翻译后的代码将客户机寄存器保存在主机寄存器中，将客户机内存作为普通主机内存，仅在块边界处回退到分发器以决定下一步运行什么。dynarec 通常比解释器快五到十倍，因为每条指令的解码成本在翻译时只支付一次，而不是每次执行都支付。

x86 到 ARM 的翻译有三件特别困难的事情，每件都是 FEX 和 Box64 投入工程精力的地方：

1. **标志位。** 几乎每条 x86 算术指令都会更新 EFLAGS 寄存器。在 ARM 上每次操作后计算这些标志位代价极高，因此一个好的 dynarec 会推迟和消除标志位计算，仅在真正读取标志位时才物化它们。
2. **向量指令。** SSE、AVX 和 x87 浮点必须映射到 ARM 的 NEON 向量寄存器（以及主机支持时的 SVE），并仔细处理 NaN 和舍入。
3. **内存模型。** x86 具有强内存模型（TSO，Total Store Ordering）；ARM 具有较弱的内存模型。在此处保持正确性微妙且成本高昂，值得单独用一节（66.5.3）来讨论。

### 66.5.2 FEXCore 流水线

FEX 是一个适用于 AArch64 主机的用户态 x86 和 x86-64 仿真器。其仿真引擎是一个名为 **FEXCore** 的库，其翻译流水线是一个清晰的四阶段设计：

#### 图示：FEXCore 翻译流水线

```mermaid
graph LR
    X86["x86-64 instruction<br/>stream"] --> DEC["Frontend decoder<br/>prefixes, REX, VEX/EVEX"]
    DEC --> DISP["OpcodeDispatcher<br/>x86 semantics to IR"]
    DISP --> IR["SSA IR"]
    IR --> PASS["PassManager<br/>optimization passes"]
    PASS --> JIT["Arm64 JIT emitter"]
    JIT --> HOST["Native AArch64<br/>code in cache"]
```

对照 FEX 源码树遍历各个阶段：

- **前端解码器**读取原始字节流并发现指令边界，处理 x86 的遗留前缀、REX 前缀以及 AVX 使用的 VEX/EVEX 编码。
- **`OpcodeDispatcher`**（`FEXCore/Source/Interface/Core/OpcodeDispatcher.cpp`，向量和 x87 处理分别拆分为 `OpcodeDispatcher/Vector.cpp` 和 `OpcodeDispatcher/X87.cpp`）将每条解码后的指令翻译为 FEX 自己的 SSA 形式中间表示。IR 操作码本身定义在 `FEXCore/Source/Interface/IR/IR.json` 中。
- **`PassManager`**（`FEXCore/Source/Interface/IR/PassManager.cpp`）对 IR 运行优化阶段。对性能最重要的有：寄存器分配（将 IR 值映射到 ARM 寄存器）、冗余标志消除（丢弃从未读取的 EFLAGS 更新），以及 x87 堆栈优化阶段。
- **JIT 后端**（`FEXCore/Source/Interface/Core/JIT/JIT.cpp`）从优化后的 IR 向代码缓存发射原生 AArch64 指令。FEX 使用自定义的 ARM64 发射器，而不是现成的汇编器，以保持代码生成快速且紧凑。

FEX 支持 MMX、SSE 到 SSE4、x87 以及 AVX/AVX2，并且它翻译多块区域而非单个基本块，通过查找缓存在缓存翻译之间进行分发。自修改代码通过检测对包含翻译代码的页面的客户机写入并作废受影响的缓存块来处理。

### 66.5.3 TSO 内存模型问题

这是整个仿真层中最重要的性能微妙之处。x86 保证 TSO：来自一个核心的存储按程序顺序对其他核心可见。ARM 则不然；它允许存储重排序，除非你插入屏障或使用 acquire/release 指令。一个为 x86 强顺序编写的多线程游戏，如果其内存操作被天真地翻译为普通 ARM 加载和存储，将会竞态并崩溃。

FEX 默认的正确回答是仿真 TSO，使用 ARM 的 acquire/release 加载和存储指令（`FEAT_LRCPC` 扩展）以及原子操作（`FEAT_LSE2` 用于 x86 允许但 ARM 通常禁止的非对齐原子操作）。这种仿真代价高昂：在弱模型上忠实再现 x86 顺序可能会使受影响的内存流量减慢约 10 倍，这在向量密集的游戏代码中感受最明显。

出口是**硬件 TSO**。某些 ARM 核心可以切换到硬件 TSO 模式；Apple Silicon 就是这样做的（这就是 Rosetta 2 快的原因），当主机 CPU 暴露此特性时，FEX 会请求该模式并放松其软件仿真，从而获得巨大收益。FEX 还提供可调参数来禁用向量访问或栈内存（栈是线程私有的，安全）的 TSO 仿真，以牺牲一点稳定性换取速度。对于手机，实际结果是骁龙的具体内存顺序能力会显著影响仿真速度，与原始时钟频率无关。

### 66.5.4 FEX Thunk：调用原生 ARM64 图形

如果 FEX 翻译*每一条*游戏进程执行的指令，包括整个 Vulkan 驱动，性能将无望。避免这种情况的杠杆是**thunking**，也称为库转发。Thunk 允许仿真后的 x86 客户机代码直接调用**原生 AArch64** 主机库，因此像 GPU 驱动这样的重型库作为原生代码运行，而不是逐条指令被翻译。

设计是两面的。在客户机端，FEX 提供一个小的 x86 存根库，呈现普通的客户机 ABI（例如客户机 `libvulkan.so`），但不包含驱动，而是将每个调用转发过边界。在主机端，一个原生 ARM64 thunk 库接收转发的调用并调用真正的主机库。FEX 源码包含了关键图形库的两端：`ThunkLibs/libvulkan/Guest.cpp` 和 `ThunkLibs/libvulkan/Host.cpp` 用于 Vulkan，以及 `ThunkLibs/libGL/` 用于 OpenGL。

#### 图示：经过仿真边界的 thunk Vulkan 调用

```mermaid
graph LR
    subgraph GuestSide["Emulated x86-64 (FEX)"]
        APP["Game / DXVK"] --> GTHUNK["Guest libvulkan thunk<br/>x86-64 stub"]
    end
    subgraph HostSide["Native AArch64"]
        HTHUNK["Host vulkan thunk"] --> REAL["Real Vulkan driver"]
    end
    GTHUNK -->|"marshal args,<br/>cross ABI"| HTHUNK
```

困难的部分是编排（marshalling）：客户机和主机在 32 位情况下对指针大小、结构体布局和调用约定存在分歧，而回调（主机库将回调的函数指针）必须以相反方向通过边界进行 trampoline。FEX 的 thunking 处理两个方向的函数指针，并在边界转换数据结构布局，通过一个 `ThunksDB.json` 来配置，该文件将每个客户机库映射到其主机覆盖层。Thunking 是 FEX 基于图形的性能可以接近原生速度的最重要原因：只有游戏的绘制调用*设置*被仿真，而驱动工作运行在原生模式下。

### 66.5.5 FEX 根文件系统要求

当 FEX 作为独立 Linux 仿真器运行时，仿真一个完整的 x86-64 *进程*，它需要一个 x86-64 根文件系统来提供客户机 glibc 和基础库；在桌面 Linux 上，`FEXRootFSFetcher` 下载一个 SquashFS 或 EroFS 映像来完成此操作。这是全仿真模型，也是 Box64 区别于 FEX 的主要方面，因为 Box64 包装主机库而不是仿真完整的客户机用户态。

然而，在 GameNative 默认的 ARM64EC 配置中，FEX 根本不作为 Linux 仿真器运行。它作为一个仅 CPU 的模块（66.5.8）插入 Wine：Windows 系统调用由 Wine 处理，而不是由客户机 glibc 处理，因此不再需要单独的 x86 根文件系统。因此，FEX 根文件系统要求是全仿真路径的一个属性，而不是 ARM64EC 默认路径的属性，去掉它是 ARM64EC 的具体优势之一。

### 66.5.6 Box64：包装的原生库

由 ptitSeb 开发的 Box64 是一个拥有相同核心工作但系统库哲学不同的 dynarec。Box64 不从根文件系统仿真 x86-64 glibc、GL 和 Vulkan，而是检测客户机何时即将调用那些知名库之一，并**替换为主机的原生 ARM64 实现**，包装每个调用以翻译调用约定。手写包装器位于 Box64 源码的 `src/wrapped/` 下，例如用于 Vulkan 的 `src/wrapped/wrappedvulkan.c` 和用于 C 库的 `src/wrapped/wrappedlibc.c`。

结果就是 Box64 不需要为其包装的库提供完整的 x86 根文件系统；它借用主机的。这使得它比 FEX 更轻量，并且是经典 Winlator 的历史默认选择，其启动链实际上是 `proot` 然后 `box64` 然后 `wine`。GameNative 的 `GuestProgramLauncherComponent` 为 glibc 路径构建了确切的 `box64 <guest exe>` 命令。其权衡是包装的正确性只取决于包装器的正确性：当包装库的行为与客户机预期不符时，可能会以全仿真方法不会出现的方式破坏。

32 位的处理是对称的。Box64 处理 x86-64；它的兄弟 **Box86** 处理 32 位 x86，对于没有 32 位 ARM 环境的主机，Box64 有一个实验性的 `BOX32` 模式，在 64 位环境中仿真 32 位环境。Box64 自己的 `docs/WINE.md` 列出了 Wine 变体矩阵（x86、x86-64、x86-64 WoW64、ARM64 WoW64）以及每个需要的 Box 组合；它是关于仿真器和 Wine 如何配合的最佳主要参考资料。

### 66.5.7 FEX 对比 Box64

#### 图示：两种仿真哲学

```mermaid
graph TB
    subgraph FEXapproach["FEX: emulate the process, thunk the hot libs"]
        F1["x86-64 rootfs<br/>(guest glibc)"] --> F2["FEXCore JIT"]
        F2 -->|"thunk"| F3["Native ARM64<br/>Vulkan / GL"]
    end
    subgraph BOXapproach["Box64: emulate the app, wrap the system libs"]
        B1["Guest x86-64 app"] --> B2["Box64 dynarec"]
        B2 -->|"wrap"| B3["Host ARM64<br/>libc / GL / Vulkan"]
    end
```

| 维度 | FEX | Box64 |
|-----------|-----|-------|
| 系统库 | 从 x86-64 根文件系统仿真 | 包装为主机原生 ARM64 |
| 磁盘占用 | 较重（完整的根文件系统） | 较轻（借用主机库） |
| 原生库逃逸 | thunk（GL、Vulkan） | 包装器（libc、GL、Vulkan 等） |
| 32 位代码 | 同一核心；WoW64/ARM64EC | 单独的 Box86，或 BOX32 |
| 精度姿态 | 完整的 IR 重编译器，严格的 TSO | 实用主义；取决于包装器保真度 |
| 在 GameNative 中的角色 | 默认（FEXCore） | 捆绑的替代品 |

两者没有普适的更好。FEX 的全仿真精度有助于处理重度修改或不常见的游戏；Box64 较轻的占用和成熟的包装器使其长期成为 Winlator 的默认选择。GameNative 同时内置两者，让容器选择。

### 66.5.8 ARM64EC 和 WoW64：仅仿真游戏本身

最重要的近期变化是架构性的，而非增量式的：停止让 Wine 本身通过仿真器运行。在“全仿真”模型中，JIT 翻译游戏*以及*所有 Wine *以及* Wine 底层的 x86 Linux 库；仿真器位于每条指令的热路径上。而 **ARM64EC** 模型则让 Wine 原生编译为 ARM64，仅仿真游戏的 x86-64 代码。

ARM64EC（"Emulation Compatible"）是 Microsoft 的 ABI，在 Wine 中重新实现，其中原生 ARM64 代码的布局使其与仿真后的 x86-64 代码可调用兼容。Wine 的系统 DLL 以这种 ABI 编译，因此当仿真后的游戏调用 Windows API 时，执行会转移到*原生* ARM64 Wine 代码，而不是继续仿真。仿真器被缩减为一个 CPU 核心，在 ABI 边界作为可加载模块插入 Wine。在此配置中，仿真器作为一个 Wine 加载的 Windows DLL：对于 64 位代码，FEX 以 `libarm64ecfex.dll` 的形式提供；对于 32 位 WoW64 路径，提供 `libwow64fex.dll`（FEX）或 `wowbox64.dll`（Box64）。GameNative 在其 `BionicProgramLauncherComponent` 中根据配置的 Wine 构建是否为 ARM64EC 来选择这些。

#### 图示：使用 ARM64EC 缩小仿真区域

```mermaid
graph TB
    subgraph Everything["Everything emulated"]
        E1["Game (x86-64)"]
        E2["Wine (x86-64)"]
        E3["Linux libs (x86-64)"]
    end
    subgraph EC["ARM64EC hybrid"]
        H1["Game (x86-64)<br/>EMULATED"]
        H2["Wine (ARM64EC)<br/>NATIVE"]
        H3["Vulkan / audio (ARM64)<br/>NATIVE"]
    end
    Everything -->|"only the game stays emulated"| EC
```

回报巨大：Windows API 工作、图形转换和音频路径都作为原生 ARM64 运行，只有游戏自身的指令流被翻译。这是 GameNative 默认采用的设计，也是为何该堆栈足够快以至于能在手机上使用的根本原因。
## 66.6 Wine：实现 Windows API

Wine 是让游戏认为自己运行在 Windows 上的那一层。模拟器处理指令，而 Wine 处理含义：游戏对 Windows API 的每一次调用，都由 Wine 在 Linux 内核之上对该 API 的重新实现来服务。

### 66.6.1 并非模拟器

其名称是一个递归缩写，「Wine Is Not an Emulator」（Wine 并非模拟器），在 ARM Android 上，这一区分并非咬文嚼字，而是架构的本质。Wine 完全不包含指令翻译。它接受一个 Windows PE 二进制文件，将其加载到 Linux 进程中，并用与 Linux 通信的本地代码来响应其 Windows API 和 NT 系统调用。在 x86-64 Linux 上，该本地代码直接运行。在 ARM Android 上，Wine *本身*要么被模拟（全模拟模型），要么作为 ARM64EC 本地编译（混合模型），但在任何情况下 Wine 都不做 x86 到 ARM 的翻译——那始终是 FEX 或 Box64 的工作。这两个层是正交的，正如 66.1.1 所述。

### 66.6.2 PE/Unix 分离

现代 Wine 围绕 Windows PE 代码与 Unix 后端之间的严格边界组织。Wine 的内置 DLL（`ntdll`、`kernel32`、`kernelbase`、`user32`、`gdi32`）编译为真正的 PE 文件，因此从游戏的角度看，它调用的是普通的 Windows DLL。那些必须触及宿主操作系统的 DLL 子集会分割成一个 PE 部分和一个 Unix 部分。

典型的例子是 `ntdll`。PE 侧（`dlls/ntdll/`）构建 `ntdll.dll`；Unix 侧（`dlls/ntdll/unix/`）构建 `ntdll.so`，这是一个 ELF 库，在启动时通过 `dlopen` 加载，其关键文件包括 `dlls/ntdll/unix/loader.c`、`dlls/ntdll/unix/virtual.c` 和 `dlls/ntdll/unix/signal_x86_64.c`。两侧之间的契约在 `dlls/ntdll/unixlib.h` 中声明。

进程启动以一个完全普通的 Linux 进程开始：一个小型加载器 `dlopen` 加载 `ntdll.so`，构建 Windows 进程控制结构（PEB 和 TEB），映射 PE 格式的 `ntdll.dll` 和初始可执行文件，连接到 wineserver，最后跳转到 PE 侧初始化，此后控制流「就像在 Windows 上一样」运行。

#### 图示：Wine 的 PE 和 Unix 两侧及系统调用边界

```mermaid
graph TD
    subgraph PE["PE world (Windows binaries)"]
        GAME["Game.exe"]
        K32["kernel32.dll / user32.dll"]
        NTPE["ntdll.dll (PE)"]
    end
    subgraph UNIX["Unix world (ELF)"]
        NTSO["ntdll.so"]
        SERVER["wineserver client"]
    end
    GAME --> K32 --> NTPE
    NTPE -->|"__wine_syscall_dispatcher"| NTSO
    NTPE -->|"WINE_UNIX_CALL"| NTSO
    NTSO --> SERVER
    NTSO --> KERNEL["Linux kernel"]
```

有两种机制跨越这个边界。NT 系统调用（`NtCreateFile`、`NtUserCreateWindowEx`）通过一个在 `dlls/ntdll/unix/signal_x86_64.c` 中设置的 `__wine_syscall_dispatcher` 进行汇聚，该分发器保存 CPU 状态、切换到 Unix 栈、索引系统调用表，并调用 Unix 实现。而带有 Unix 后端但不经过 NT 表的 DLL 则使用 `WINE_UNIX_CALL`。Wine 通过显式的、类似 NT 的系统调用边界来路由 Windows API 调用，这一事实正是使得 66.5.8 中的 ARM64EC 和 WoW64 转译成为可能的原因：该边界已经存在，可供挂钩。

### 66.6.3 wineserver

wineserver 是一个独立的守护进程，大致为 Wine 提供 Windows 内核在 Windows 上提供的服务。共享同一个前缀的每个 Wine 进程都通过 wineserver 共享 NT 保存在内核空间中的内容：句柄和对象命名空间、同步对象（事件、互斥体、信号量）、进程和线程、窗口管理状态以及注册表。

客户端通过一个 `AF_UNIX` 套接字与之通信，通过 `wine_server_call` 进行请求的编组；服务器的请求处理程序位于 `server/request.c` 中。该套接字位于一个以前缀的设备号和 inode 为键的每个前缀目录中，因此每个前缀都有自己的服务器。一个非常重要的细节是，套接字使用标准的 `SCM_RIGHTS` 辅助数据技术在进程间传递**文件描述符**，因此 Windows 的 `HANDLE` 可以由服务器传递过来的真实 Linux fd 支持。

在手机上，性能问题至关重要。游戏会不断地同步线程，而经典的「每次都询问 wineserver」模型使得每次同步都成为一次套接字往返。Wine 已逐步将同步操作移出服务器：**esync**（基于 eventfd）、**fsync**（基于 futex），以及最近的 **ntsync**，这是一个暴露 `/dev/ntsync` 的 Linux 内核驱动程序，在内核中模拟 NT 同步原语。更快的路径是否可用取决于宿主内核：Android 内核可能根本不暴露 `/dev/ntsync`，在这种情况下，堆栈会回退到基于 futex 的 fsync，而 Android 是支持 futex 的。

### 66.6.4 前缀、C: 盘和注册表

一个 **Wine 前缀（Wine prefix）**（`WINEPREFIX`，此处为 rootfs 内的 `/home/xuser/.wine`）是一个自包含的虚拟 Windows 安装：拥有自己的 C: 盘、自己的注册表以及自己的 wineserver。在内部，`drive_c/windows/system32` 存放 64 位系统 DLL，`drive_c/windows/syswow64` 存放 32 位 DLL（保留了 Windows 的命名反转），而 `dosdevices/` 存放将驱动器号映射到宿主路径的符号链接。注册表以文本 `.reg` 文件的形式存储在前缀根目录下（`system.reg` 对应 HKLM，`user.reg` 对应 HKCU），并由 wineserver 实时提供服务。

这种布局正是容器可移植且可丢弃的原因：它只是一个目录树。GameNative 的每个游戏容器实际上就是每个游戏的前缀，这使得两个拥有冲突 DLL 或注册表需求的游戏能够相互隔离。

### 66.6.5 DLL 覆盖：DXVK 如何替换 Wine 的 Direct3D

Wine 对每个 DLL 决定是使用自己的内置实现，还是使用放置在前缀中的**原生** DLL。该选择由 `WINEDLLOVERRIDES` 环境变量以及 `HKCU\Software\Wine\DllOverrides` 下的注册表项驱动。这个单一的机制正是整个图形加速路径得以安装的方式：DXVK 和 VKD3D-Proton 提供的 PE DLL 名称与 Wine 内置的 Direct3D DLL 完全一致（`d3d9.dll`、`d3d11.dll`、`dxgi.dll`、`d3d12.dll`），安装程序将它们复制到前缀的 `system32`/`syswow64` 中，并将这些名称设置为 `native`。下次游戏调用 `D3D11CreateDevice` 时，Wine 的加载器会将 `d3d11.dll` 解析为 DXVK 文件，而不是自己的基于 `wined3d` 的内置实现，于是 Direct3D 现在被翻译为 Vulkan（66.7），而非 OpenGL。

### 66.6.6 Wine 与模拟器的交汇

将 66.5 和 66.6 联系在一起：在 ARM64EC 配置中，Wine 是原生 ARM64EC，其 DLL 在系统调用边界处切换到原生代码，而模拟器（`libarm64ecfex.dll` 或 WoW64 辅助程序）仅用于运行游戏的 x86-64 指令流。在全模拟配置中，Wine 全部是 x86-64，并运行在 Box64 或 FEX 之上，基于 rootfs 的 glibc。两种配置为游戏呈现完全相同的 Windows；它们之间的区别仅在于游戏之下有多少进程是被模拟的、有多少是原生的——而这正是帧率的最大决定因素。
## 66.7 图形：从 Direct3D 到 Adreno GPU

图形是整个技术栈成败的关键环节，也是本书中最长的翻译链：x86-64 游戏发出的 Direct3D 调用，最终会变成由手机 Adreno 驱动执行、并由 SurfaceFlinger 合成的 Vulkan 命令。这条链上的每一环都是一项独立技术。

### 66.7.1 翻译链

#### 图：完整的 Direct3D 到显示链路

```mermaid
graph TD
    GAME["Game: Direct3D 9/11/12 calls"]
    DXVK["DXVK / VKD3D-Proton<br/>(D3D to Vulkan)"]
    GUESTVK["Guest Vulkan ICD<br/>(thunk or Vortek client)"]
    BRIDGE["Boundary cross<br/>(thunk / IPC / wrap)"]
    HOSTVK["Android Vulkan loader<br/>libvulkan"]
    DRIVER["Adreno Vulkan driver<br/>(or Turnip)"]
    SURFACE["ANativeWindow<br/>to SurfaceFlinger"]

    GAME --> DXVK --> GUESTVK --> BRIDGE --> HOSTVK --> DRIVER
    DRIVER --> SURFACE
```

这条链被 66.4 节提到的 libc 边界分为两半。边界之上（Windows/客户机侧），Direct3D 被转换为 Vulkan；边界之下（Android 侧），Vulkan 抵达真实驱动，帧到达显示器。所有有趣的工程挑战都集中在如何跨越这个边界。

### 66.7.2 D3D 到 Vulkan：DXVK、VKD3D 及回退方案

多个翻译器覆盖了不同版本的 Direct3D，它们都以 Wine DLL 覆盖（66.6.5）的形式安装：

- **DXVK**：将 Direct3D 9/10/11 翻译为 Vulkan。它提供 `d3d9.dll`、`d3d11.dll`、`dxgi.dll` 及相关 DLL。在 GameNative 容器中，它是默认的 `DEFAULT_DXWRAPPER`。
- **VKD3D-Proton**：将 Direct3D 12 翻译为 Vulkan，提供 `d3d12.dll` 和 `d3d12core.dll`。它是 Valve 对 WineHQ 自身 vkd3d 进行调优后的分支，专门为游戏性能优化。
- **D8VK**：将 DXVK 向下扩展到 Direct3D 8。
- **wined3d**：Wine 内置的回退方案，将 Direct3D 翻译为 OpenGL 而非 Vulkan。速度较慢，仅在与 DXVK 不兼容的游戏中使用。
- **cnc-ddraw**：处理旧版 DirectDraw 游戏。

关键架构要点在于：在 ARM64EC 上，这些翻译器是原生的 ARM64 代码（66.5.8）。只有游戏的 D3D *调用* 来自模拟代码；将一帧的绘制调用转换为 Vulkan 命令缓冲区的繁重工作则以原生方式运行。这就是为什么手机上的 DXVK 远快于在完全模拟的 x86 Wine 内部翻译 Direct3D 的替代方案。

### 66.7.3 抵达真实 GPU：Turnip 和 Vortek

Vulkan 命令现在必须到达实际的 Adreno GPU，而有两种实现策略，这是图形设计中最重要的分支。

**Turnip** 是 Mesa 为 Adreno GPU 提供的开源 Vulkan 驱动。该技术栈附带了一个 Turnip 构建（并可以通过 adrenotools（66.4.2）侧载更新版本），因此客户机拥有一个完整且真实的 Vulkan 实现，可直接与 Adreno 内核接口通信。Turnip 存在的原因是：手机自带的 Vulkan 驱动对于 Wine 和 DXVK 产生的非典型工作负载往往不完整或存在缺陷；使用已知良好的 Mesa 驱动可以绕过这一问题。在 FEX 领域，客户机通过 **thunk** 机制（66.5.4）访问 Turnip：客户机的 `libvulkan` 存根将调用转发至原生 Turnip。

**Vortek** 是 Winlator 自带的 Vulkan 兼容层，它采用 66.4.5 节描述的 IPC 路线，而非 thunk 方式。它采用客户端/服务器设计：客户机链接一个轻量级的 Vortek Vulkan **ICD**（从 `assets/.../vortek-*` 归档中注入 rootfs），该 ICD 将所有 Vulkan 调用序列化为命令流，并通过 Unix 套接字发送给 **原生 Android 服务器**（预构建的 `libvortekrenderer.so`，由 `VortekRendererComponent` 驱动）。服务器在设备的真实 Vulkan 驱动上重放这些命令，并在此过程中可以修补 SPIR-V 着色器、解码主机驱动缺少的纹理格式以及模拟各种功能。Vortek 成为 GameNative 默认图形驱动的原因正是：套接字边界使其能够应对 glibc/`bionic` 不匹配的问题——客户机和主机驱动从不共享地址空间。

#### 图：Turnip（thunk）与 Vortek（IPC）两种 GPU 访问路径

```mermaid
graph TB
    subgraph TurnipPath["Turnip: native driver in-process via thunk"]
        TG["Guest Vulkan (DXVK)"] -->|"thunk"| TN["Turnip (Mesa) native"]
        TN --> TK["Adreno kernel DRM"]
    end
    subgraph VortekPath["Vortek: serialize over a socket"]
        VG["Guest Vortek ICD"] -->|"command stream<br/>over Unix socket"| VS["Native Vortek server"]
        VS --> VD["Device Vulkan driver"]
        VD --> VK2["Adreno kernel DRM"]
    end
```

对于非 Vulkan 或低端场景，还存在其他少量路径：**Zink**（Mesa 的 OpenGL-on-Vulkan）、**VirGL**（一种使用自有客户端/服务器的 virtio-gpu 虚拟 3D 渲染器）以及 **llvmpipe**（最后的纯 CPU 软件光栅化器）。Zink 值得特别一提，因为它与 AOSP 组件在客户机侧形成了镜像：当客户机需要 OpenGL 而主机只有一个良好的 Vulkan 驱动时，Zink 将 GL 重新表达为 Vulkan，这与 Android 自身为调用 OpenGL ES 的原生应用提供的 **ANGLE** (`external/angle/`) 所做的完全相同（第 13 章）。ANGLE 在大多数设备上并非平台的默认 GLES 驱动（EGL 加载器本身在 `frameworks/native/opengl/libs/EGL/Loader.cpp:555` 中有说明）；它是按应用或系统范围选择的。Windows 游戏技术栈不经过 ANGLE，因为客户机在 rootfs 内部运行自己的 GL 到 Vulkan 转换（Zink 或 `wined3d` 的 GL 输出），并通过 Vulkan 加载器访问设备；这种平行关系是概念上的，而非共享代码路径。

### 66.7.4 Android Vulkan 加载器

无论使用哪条客户机路径，技术栈的底层都是第 13 章中同一个 AOSP Vulkan 加载器。该加载器在 `frameworks/native/vulkan/libvulkan/driver.cpp` 中发现并加载设备的 Vulkan 驱动；`LoadDriver` 例程（`frameworks/native/vulkan/libvulkan/driver.cpp:153`）使用 `android_dlopen_ext`（`frameworks/native/vulkan/libvulkan/driver.cpp:171`）并带上 66.4.2 节提到的命名空间标志打开 HAL 驱动（`vulkan.<board>.so`），因为该驱动存在于受限的链接器命名空间中。一个原生渲染器（如 Vortek 的服务器或经过 thunk 的 Turnip）最终只是该加载器和该驱动的另一个客户端，这就是为什么整个架构无需任何平台修改就能正常运作：GPU 是通过任何 Android 游戏都使用的同一个公共 Vulkan 接口来访问的。

### 66.7.5 呈现：应用内 Surface

渲染后的帧必须变成屏幕上的像素。游戏并没有获得真实的 X 显示或真实的窗口系统；它得到的是 GameNative 的 **应用内 X 服务器**，这是一个在应用内部实现的小型 X11 服务器（`com.winlator.xserver`，原生代码位于 `app/src/main/cpp/winlator/`），它接收游戏的输出以及游戏绘制所用的窗口。X 服务器的内容通过 Vulkan 绘制并呈现到 Android **Surface** 上。

最后一步使用了第 13 章中的原生窗口 API。帧通过 `ANativeWindow` 到达合成器；对于 CPU 访问路径，使用的函数是 `ANativeWindow_lock`（`frameworks/native/libs/nativewindow/include/android/native_window.h:179`）和 `ANativeWindow_unlockAndPost`（`frameworks/native/libs/nativewindow/include/android/native_window.h:188`），而零拷贝 GPU 路径则将 `AHardwareBuffer`（`frameworks/native/libs/nativewindow/include/android/hardware_buffer.h:479`，通过 `AHardwareBuffer_allocate` 分配）绑定为 Vulkan 交换链图像，从而使 GPU 直接渲染到 SurfaceFlinger 可以扫描输出的缓冲区中。从 SurfaceFlinger 开始（第 24 章），游戏的帧就只是合成到显示器的另一层。

### 66.7.6 帧生成

作为可选的最后润色，GameNative 可以插入一个 Vulkan 隐式层来执行帧生成——通过拦截 `vkQueuePresentKHR`，在渲染帧之间插值生成合成帧。从 Vulkan 的角度看，这是一个层，嵌入到加载器的层链中，它说明了图形栈的大部分是由标准 Vulkan 扩展点（而非自定义钩子）构建而成的。
## 66.8 音频：从 WASAPI 到 AAudio

音频的链路比图形短，但同样跨越了 libc 边界，其解决方案采用第 66.4.5 节的 IPC 模式：一个真实的音频服务器运行在 Android 端，客户机（guest）作为客户端连接至该服务器。

### 66.8.1 Wine 的音频后端

Windows 游戏通过若干前端 API（通过 `mmdevapi` 的现代 WASAPI、旧式 DirectSound 或老旧的 `winmm`/`waveOut`）发出音频。Wine 将它们全部映射到运行时选定的单一后端驱动上。此处关键的后端是 `winepulse.drv`，它面向 **PulseAudio**；备选项包括 `winealsa.drv`（ALSA）和 `wineoss.drv`（OSS）。每个后端都是一个 PE 驱动 DLL，配以一个调用宿主音频客户端库的 Unix `.so`。在 ARM64EC 配置下，后端及其客户端库均为原生 ARM64，因此音频混音和传输不经过模拟；只有游戏对前端 API 的调用才会穿越模拟器。

### 66.8.2 应用内部的 PulseAudio 服务器

未 Root 的应用无法获得系统 PulseAudio 守护进程，因此该栈自带一个服务器。GameNative 的 `PulseAudioComponent` 从捆绑的原生库（`libpulse.so`，以及 `jniLibs/` 中的 `libpulsecommon`/`libpulsecore` PulseAudio 13 库）启动一个 PulseAudio 服务器。Wine 的 `winepulse.drv` 通过 PulseAudio 常规套接字协议连接到此服务器，就像连接到桌面 PulseAudio 一样。由于约定是 PulseAudio 有线协议，客户机端（glibc，可能经过模拟）和服务器端（`bionic`，原生）在无需共享地址空间的情况下通过 libc 边界协同工作。

#### 图：从游戏到扬声器的音频路径

```mermaid
graph LR
    GAME["Game: WASAPI / DirectSound"] --> WP["winepulse.drv"]
    WP -->|"PulseAudio protocol<br/>over socket"| PA["PulseAudio server<br/>(in app, native)"]
    PA --> AA["AAudio / AudioTrack"]
    AA --> HAL["Audio HAL to speaker"]
```

### 66.8.3 ALSA 桥接

Winlator 还提供了一条更低层次的 ALSA 路径。根文件系统携带了一个自定义 ALSA PCM 插件（Winlator 的 `android_alsa`，`module_pcm_android_aserver.c`），它暴露了一个“android aserver”PCM 设备；在 Android 端，`com.winlator.alsaserver` 实现了服务器端点，一个原生客户端（`app/src/main/cpp/winlator/` 音频代码）将 PCM 帧传递给应用。无论音频走 PulseAudio 路径还是 ALSA 路径，其结构完全相同：一个客户机音频 API、一个套接字、以及一个原生 Android 端点。

### 66.8.4 通过 AAudio 到达扬声器

Android 端点最终将解码后的 PCM 写入 Android 音频流。其自然 API 是第 15 章的 **AAudio**：使用 `AAudio_createStreamBuilder`（`frameworks/av/media/libaaudio/include/aaudio/AAudio.h:1216`）创建流，配置并打开，然后通过 `AAudioStream_write` 馈送数据，之后帧经由音频 HAL 流向扬声器。（较旧或受 `targetSdk` 约束的版本可能改用 `AudioTrack` 或 OpenSL ES，但 AAudio 是现代化的低延迟路径。）因此，音频链的终点与任何原生 Android 游戏音频的终点完全相同，都落脚于 AOSP 子系统中。

### 66.8.5 延迟

将音频路由经过客户机 API、套接字和服务器所带来的代价是延迟。该栈专门对此进行了调优：PulseAudio 被配置为采用特意增大的缓冲区（容器设置了 `PULSE_LATENCY_MSEC`，大约一百多毫秒），以牺牲响应速度换取在模拟和 IPC 引入的抖动下无卡顿的播放。这是一个务实的取舍；要通过这么多层实现完全精准的音频延迟是不可能的，但对于大多数游戏来说，稳定的播放比几十毫秒的滞后更为重要。
## 66.9 综合实例：追踪三条路径

整合本章内容最清晰的方式是跟随三个不同的操作，从游戏层深入 Android 平台，并观察每个操作如何通过各层走不同的路线。

#### 图示：三种操作，三种穿越堆栈的路线

```mermaid
graph TD
    subgraph G["Windows game (emulated x86-64)"]
        D3D["D3D11 draw call"]
        FILE["CreateFile call"]
        SND["WASAPI write"]
    end
    D3D -->|"native ARM64"| DXVKn["DXVK to Vulkan"] --> GPUn["Vortek / Turnip to Adreno"]
    FILE -->|"NT syscall"| NTDLL["ntdll syscall dispatcher"] --> WS["wineserver + Linux fd"]
    SND -->|"native ARM64"| PULSEn["winepulse to PulseAudio"] --> AAUDIOn["AAudio"]
```

1. **Direct3D 11 绘制调用。** 游戏的 `ID3D11DeviceContext::Draw` 是一个 x86-64 调用（模拟执行）。它进入 DXVK（在 ARM64EC 上为原生代码），构建一个 Vulkan 命令缓冲区，然后通过 thunk（Turnip）或 socket（Vortek）跨越 libc 边界到达 Adreno 驱动，最终结果由 SurfaceFlinger 合成。整个过程几乎无需模拟，只有原始调用点需要模拟。

2. **`CreateFile` 调用。** 游戏请求打开一个文件。这是一个 Windows API 调用，转化为 NT 系统调用，通过 Wine 的 `__wine_syscall_dispatcher` 进入 `ntdll.so`，该模块请求 wineserver 翻译 Windows 路径并通过 socket 返回一个真实的 Linux 文件描述符。随后 PRoot 或 `libredirect` 将路径重新映射到根文件系统（rootfs）中，最终 Linux 的 `openat` 操作落到应用的私有存储区。这里没有 GPU、没有音频，与路径 1 的机制完全不同。

3. **音频缓冲区写入。** 游戏的 WASAPI 写入调用进入 `winepulse.drv`（ARM64EC 上的原生代码），该驱动通过 PulseAudio socket 将 PCM 数据发送到应用内服务器，服务器将其写入 AAudio 流，最终到达扬声器。

三种操作，三条完全不同的路径，只有图中画在模拟框内的部分才真正需要逐条指令翻译。整个堆栈的艺术就在于保持这个框尽可能小。
## 66.10 Android 17 对兼容栈的改动

本章中的翻译项目均未纳入 AOSP，因此 Android 17 并未「新增」一个 Windows 游戏运行时环境。17 所做的是移动兼容栈所依赖的*平台底层*，有三项变化值得重点关注，因为每项变化要么对上层有利，要么带来约束。

### 66.10.1 兼容栈所依赖的平台接口保持稳定

整个设计之所以可行，是因为它只触及公开、稳定的 AOSP 表面层：Vulkan 加载器（`frameworks/native/vulkan/libvulkan/driver.cpp`）、原生窗口 API（`frameworks/native/libs/nativewindow/include/android/native_window.h`）、`AHardwareBuffer`、AAudio（`frameworks/av/media/libaaudio/include/aaudio/AAudio.h`）、`ASharedMemory`（`frameworks/native/include/android/sharedmem.h`）、`android_dlopen_ext` 命名空间标志（`bionic/libc/include/android/dlext.h`）以及链接器的 W^X 规则（`bionic/linker/linker_phdr.cpp`）。在 Android 17 中，所有这些接口都以与前面章节依赖的相同契约存在，这正是 Winlator 类应用无需平台补丁就能跨版本持续运行的原因：该兼容栈在底层没有发明任何新东西，因此它继承了该版本公开的 Vulkan、音频和链接器表面所提供的一切。

### 66.10.2 Berberis 不属于此兼容栈，且 17 对其进行了重组

人们很容易认为 Android 自身的二进制翻译器必然参与其中。事实并非如此。Android 17 重组了 **Berberis**（第 19 章）：其 CPU 模拟核心的每个模块都整合到一个新的 `frameworks/libs/binary_translation/cpu_emulation/` 目录下，三层引擎（`cpu_emulation/interpreter/`、`cpu_emulation/lite_translator/`、`cpu_emulation/heavy_optimizer/`）以及层调度器（`cpu_emulation/translator/`）现在作为兄弟子目录存在于此目录下。但 Berberis 是将 **riscv64 客户代码翻译到 x86_64 主机**（`frameworks/libs/binary_translation/README.md`），并通过 Native Bridge（`frameworks/libs/binary_translation/native_bridge/`）接入 ART。这对于运行 PC 游戏而言方向相反（riscv64 到 x86_64，而非 x86-64 到 AArch64）且集成点错误（ART 内部的 APK 代码，而非整个 Windows 进程）。17 的重组是真实的，且与第 19 章相关，但本章毫无变化：这里的 x86-64 到 AArch64 翻译仍完全由 FEX 和 Box64 完成，AOSP 自带的翻译器并未与之竞争。

### 66.10.3 ANGLE 的位置与局限

Android 的 GLES 到 Vulkan 翻译器 **ANGLE**（`external/angle/`，第 13 章）是平台自身对「在仅支持 Vulkan 驱动的硬件上表达 OpenGL ES」的解决方案，它在概念上与客户机内部的 Zink 和 `wined3d` 到 GL 的路径有所重叠。人们很容易认为 ANGLE 在 Android 17 上是「默认方案」，但 EGL 加载器自身的注释明确指出它在大多数设备上并非默认的 GLES 驱动（`frameworks/native/opengl/libs/EGL/Loader.cpp:555`）；它需要按应用或通过系统配置启用。对于本兼容栈，实际要点未变：客户机自行执行其 GL 或 D3D 到 Vulkan 的翻译，并通过 Vulkan 加载器访问 GPU，因此设备的 ANGLE 设置对 Windows 游戏既无益也无碍。两者以 libc 分界线为界，分别从不同侧面解决同类问题，并非共享路径。

---
## 66.11 动手尝试

这些练习需要使用 GameNative 源码的检出副本，以及一台安装了 Winlator 类应用的设备或模拟器。阅读源码只需克隆即可；在设备上执行的步骤假设你已经合法安装了此类应用和你拥有的一款游戏。

1. **从默认配置中读取栈信息**。克隆 GameNative 并打开
   `app/src/main/java/com/winlator/container/Container.java` 和
   `app/src/main/java/com/winlator/core/DefaultVersion.java`。记下默认的模拟器、图形驱动、音频驱动、DX 包装器，以及 Wine、DXVK、VKD3D 和 Turnip 的固定版本。你刚刚从两个文件中重建了整个默认管线。

2. **找到启动命令**。阅读
   `app/src/main/java/com/winlator/xenvironment/components/GuestProgramLauncherComponent.java`
   并定位它组装 `box64 <guest exe>` 命令的位置，然后阅读
   `BionicProgramLauncherComponent.java` 并找到它根据 Wine 构建是否为 ARM64EC 进行分支的位置。比较两条启动路径。

3. **检查捆绑的组件**。列出 `app/src/main/assets/` 并识别
   FEX、Box64、DXVK 和 Vulkan 驱动对应的 `.tzst`/`.txz` 归档文件，以及按需获取其余部分的 `*_download.json` 清单文件。注意哪些组件位于 APK 中，哪些是下载的。

4. **在设备上观察进程**。在应用运行游戏时，使用
   `adb shell ps -A` 并查找运行在该应用 UID 下的 Wine、wineserver、PulseAudio 和 X 服务器进程。然后对 Wine 进程执行 `adb shell cat /proc/<pid>/maps`，观察 JIT 的匿名可执行映射以及 rootfs 库。

5. **查看套接字**。在 Wine 进程上运行 `adb shell ls -l /proc/<pid>/fd`，找到将其连接到 wineserver、Vulkan 渲染器和 PulseAudio 的 Unix 域套接字。这些正是 66.4.5 中边界跨越的可视化体现。

6. **探索容器前缀**。在应用的数据目录下找到容器的 Wine 前缀，检查 `drive_c/windows/system32` 中覆盖 Wine 内置 Direct3D 的 DXVK DLL，以及 `user.reg` 中将这些 DLL 引入的 `Software\Wine\DllOverrides` 条目。

7. **确认 AOSP 接触点**。在 AOSP 检出副本中，打开
   `frameworks/native/vulkan/libvulkan/driver.cpp` 的 `LoadDriver` 函数（第 153 行），确认驱动是通过带有命名空间的 `android_dlopen_ext` 打开的；这是整个图形栈最终汇聚的公共接口。
## 66.12 总结

在未 root 的 ARM 安卓手机上运行 Windows 游戏，本质上是一层接一层的单用途翻译层（translation layer）堆叠而成，每一层负责弥合 Windows x86-64 游戏与本书其余部分所覆盖的 AOSP 内部机制之间的一个差距。

| 层 | 解决的问题 | 关键技术 |
|-------|-------------------|----------------|
| GameNative 应用 | 编配、商店前端、打包 | Pluvia + Winlator 嫁接，GPL-3.0 |
| rootfs（imagefs） | 不需要 root 的 glibc Linux 用户空间 | 提取到应用存储中的 Ubuntu 目录树，通过 PRoot 或 bionic 加载器进入 |
| bionic 重定向 | 在 `bionic` 系统上运行 glibc 软件 | 路径重写、SysV-SHM-over-ashmem、IPC 服务器 |
| FEX / Box64 | 在 AArch64 上运行 x86-64 指令 | 动态重编译（dynarec）、TSO 模拟、thunk 与包装库 |
| ARM64EC / WoW64 | 仅模拟游戏自身 | 原生 ARM64 Wine、模拟器作为 DLL |
| Wine | 在 Linux 上提供 Windows API | PE/Unix 分离、wineserver、DLL 覆盖 |
| DXVK / VKD3D | 在 Vulkan GPU 上运行 Direct3D | D3D 到 Vulkan，作为原生 DLL 覆盖安装 |
| Turnip / Vortek | 将 Vulkan 映射到真实 Adreno GPU | 通过 thunk 的 Mesa 驱动，或通过套接字的客户端/服务器 |
| PulseAudio | 将 Windows 音频输出到扬声器 | 应用内音频服务器，通过 AAudio 输出 |

反复出现的经验总结：

1. **两种正交的翻译。** 指令集翻译（FEX/Box64）与 Windows API 翻译（Wine）是完全独立的问题；混淆这两者是理解这些应用工作原理时最常见的错误。

2. **尽可能少模拟。** 栈中的每一次性能提升都来自于将工作移出模拟环境：GPU 驱动的 thunk 和包装（wrapper）、原生 ARM64 DXVK，以及最重要的 ARM64EC，后者只模拟游戏自己的代码。

3. **libc 边界是难点。** glibc 和 `bionic` 不能共享一个进程，跨越这一边界的三种方式（IPC、ABI thunk、或在 `bionic` 上原生运行）决定了栈中的每一项设计决策。

4. **底层全是标准 AOSP。** Vulkan 加载器、`ANativeWindow`、`AHardwareBuffer`、AAudio、链接器命名空间、`ASharedMemory` 以及 W^X 规则，都是任何 Android 应用所使用的同一套平台接口。翻译栈在底层没有发明任何新东西；其高明之处在于从许多层之上的 Windows 游戏触及这些公共接口。

### 关键源文件参考

| 文件 | 用途 |
|------|---------|
| `bionic/libc/include/android/dlext.h:115` | `ANDROID_DLEXT_USE_NAMESPACE`，将驱动加载到指定的链接器命名空间中 |
| `bionic/libc/include/android/dlext.h:80` | `ANDROID_DLEXT_USE_LIBRARY_FD`，从文件描述符加载库 |
| `bionic/linker/linker_phdr.cpp:1057` | 拒绝同时可写且可执行的 ELF 段（W^X） |
| `bionic/libc/include/sys/mman.h:183` | `memfd_create`，匿名共享内存的后端 |
| `frameworks/native/include/android/sharedmem.h:78` | `ASharedMemory_create`，SysV-SHM 重定向的主机端 |
| `frameworks/native/vulkan/libvulkan/driver.cpp:153` | `LoadDriver`，发现并打开设备 Vulkan 驱动 |
| `frameworks/native/libs/nativewindow/include/android/native_window.h:179` | `ANativeWindow_lock`，CPU 渲染路径 |
| `frameworks/native/libs/nativewindow/include/android/native_window.h:188` | `ANativeWindow_unlockAndPost`，将帧提交到合成器 |
| `frameworks/native/libs/nativewindow/include/android/hardware_buffer.h:479` | `AHardwareBuffer_allocate`，零拷贝 GPU 渲染缓冲区 |
| `frameworks/av/media/libaaudio/include/aaudio/AAudio.h:1216` | `AAudio_createStreamBuilder`，音频路径的 Android 接收端 |