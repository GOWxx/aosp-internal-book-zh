# 第8章：内存管理

内存管理（Memory Management）可以说是移动操作系统中最为关键的一个子系统。Android 设备在严苛的物理限制下运行 —— 一部旗舰手机可能只有 8–16 GB 的 RAM，但用户通常会安装几十个应用，并期望能够在它们之间瞬间切换。本章将深入剖析 AOSP 如何自上而下地编排内存，从硬件页表一直延伸到开发者直接交互的 Java `onTrimMemory()` 回调。我们将沿着整条路径逐层追踪：Linux 内核的虚拟内存子系统、用户空间的低内存杀手守护进程（lmkd）、cgroup 记账、压缩交换（zRAM）、图形缓冲区分配（ION/DMA-BUF）、匿名共享内存（ashmem/memfd）、性能分析工具，以及那些以安全为导向、用于防范漏洞利用的内存加固机制。

Android 17 重塑了这一软件栈的下半部分。zRAM 管理从 `system_server` 和启动时的 `swapon_all` 路径中移出，由新的原生 Rust 守护进程 —— 内存管理守护进程（`mmd`，位于 `system/memory/mmd/`）接管，并且该守护进程还引入了按进程的 zRAM 回写与预取。随之配套的另一个守护进程 —— 进程内存守护者（`pmgd`，位于 `system/memory/guardian/`）在 lmkd 的全局查杀之外，新增加了按进程的内存强制执行机制。第 8.10 节将深入介绍 `mmd`，并交叉引用第 29 章，`pmgd` 作为电源与进程生命周期叙述的一部分在该章中予以说明。该平台还正处于从 4 KB 页到 16 KB 页大小的过渡期；第 8.11 节将解释更大的页大小如何对整个内存子系统产生连锁反应（第 7 章涵盖了同一迁移过程中 bionic 链接器一侧的实现）。

每一节所引用的都是基于 AOSP 树根目录的实际源文件。当出现类似 `system/memory/lmkd/lmkd.cpp` 这样的路径时，它们均相对于 AOSP 检出树的根目录。
## 8.1 内存架构

### 8.1.1 虚拟内存基础

Android 运行在 Linux 内核之上，后者为每个进程提供了独立的虚拟地址空间（Virtual Address Space）。
在 64 位 ARM 设备（AArch64）上，内核通常使用 39 位或 48 位的虚拟地址空间，
每个进程最多可拥有 256 TB 的可寻址内存 —— 远超任何物理设备实际所包含的容量。CPU 中的内存管理单元（Memory Management Unit, MMU）通过多级页表（Page Tables）将虚拟地址转换为物理帧号（Physical Frame Number）。

```
Virtual Address (48-bit example)
+--------+--------+--------+--------+-----------+
| L0 idx | L1 idx | L2 idx | L3 idx | Page Offs |
| (9 bit)| (9 bit)| (9 bit)| (9 bit)| (12 bit)  |
+--------+--------+--------+--------+-----------+
         |
         v
    Page Table Walk (4 levels on AArch64)
         |
         v
    Physical Frame Number + Offset = Physical Address
```

对 Android 开发者和平台工程师而言，关键概念如下：

| 概念 | 描述 |
|---|---|
| **页面（Page）** | 内存管理的最小单位；ARM64 上历史默认 4 KB，Android 17 正在推动向 16 KB 页面的过渡（见第 8.11 节） |
| **页表（Page Table）** | 将虚拟地址映射到物理地址的层级结构 |
| **TLB** | 变换后备缓冲器（Translation Lookaside Buffer）—— 用于缓存近期地址转换结果的硬件缓存 |
| **缺页异常（Page Fault）** | 当某个虚拟地址没有有效映射时触发的 CPU 异常 |
| **按需分页（Demand Paging）** | 页面只在首次访问时才分配（轻微缺页）或从后备存储加载（严重缺页） |
| **写时复制（Copy-on-Write, CoW）** | 共享页面仅在某个进程写入时才被复制 —— 对 `fork()` 和 Zygote 至关重要 |

### 8.1.2 进程地址空间布局

每个 Android 进程都通过 `fork()` 从 Zygote 继承其初始地址空间。64 位设备上的大体布局遵循以下模式：

```mermaid
graph TD
    subgraph "Process Virtual Address Space (64-bit)"
        A["0x0000000000000000<br/>NULL page (unmapped)"]
        B["Program text (.text)<br/>Executable code"]
        C["Read-only data (.rodata)"]
        D["Initialized data (.data, .bss)"]
        E["Heap (brk/sbrk)<br/>grows upward"]
        F["Memory-mapped regions (mmap)<br/>shared libraries, file mappings,<br/>anonymous mappings"]
        G["Thread stacks<br/>(each ~1 MB default)"]
        H["[stack] - main thread stack<br/>grows downward"]
        I["0x0000007fffffffff<br/>User space limit (39-bit VA)"]
        J["--- Kernel / User boundary ---"]
        K["0xffffff8000000000<br/>Kernel virtual address space"]
    end

    A --> B --> C --> D --> E --> F --> G --> H --> I --> J --> K

    style A fill:#ff6666,color:#000
    style J fill:#ffcc00,color:#000
    style K fill:#66aaff,color:#000
```

在此布局中，Android 添加了若干特殊区域：

- **Dalvik/ART 堆（Heap）**： 位于 mmap 区域内的 Java/Kotlin 对象托管堆。ART 使用 `mmap(MAP_ANONYMOUS)` 来创建大对象空间（Large Object Space）、非移动空间（Non-moving Space）以及其他 GC 空间。
- **JIT 代码缓存（JIT Code Cache）**： ART 的 JIT 编译器通过 `mmap(PROT_READ | PROT_EXEC)` 为已编译的方法分配可执行内存。
- **Ashmem / memfd 区域**： 用于 Binder 事务、图形缓冲区以及进程间数据共享的共享内存段。
- **栈保护页（Stack Guard Pages）**： 每个线程的栈都由未映射的保护页界定，用于捕获栈溢出。

### 8.1.3 内核空间 vs. 用户空间内存

内核将虚拟地址空间的上半部分保留给自己使用。用户态进程无法访问内核内存（由 MMU 强制执行）。这种隔离是实现系统稳定性的基础 —— 一个有问题的应用无法破坏内核数据结构。

内核内存被划分为以下几个区域：

| 区域 | 用途 |
|---|---|
| **线性映射（Linear mapping）** | 直接映射所有物理 RAM（以偏移方式进行恒等映射） |
| **vmalloc 区** | 虚拟连续但物理上分散的分配 |
| **模块空间（Module space）** | 可加载的内核模块 |
| **固定映射（fixmap）** | 编译时确定的、用于特殊硬件的固定虚拟地址 |
| **PCI I/O 空间** | 外设的内存映射 I/O |

Android 的内核配置添加了若干重要的内存相关特性：

```
# Typical Android kernel config excerpts
CONFIG_ZRAM=y                    # Compressed swap in RAM
CONFIG_MEMCG=y                   # Memory cgroup support
CONFIG_PSI=y                     # Pressure Stall Information
CONFIG_TRANSPARENT_HUGEPAGE=y    # THP for reduced TLB misses
CONFIG_KSM=y                     # Kernel Same-page Merging (optional)
CONFIG_KASAN=y                   # Kernel Address Sanitizer (debug builds)
CONFIG_ARM64_MTE=y               # Memory Tagging Extension (ARMv8.5+)
```

### 8.1.4 内存区域与 NUMA

Linux 内核将物理内存组织为若干个区域（Zone）：

```mermaid
graph LR
    subgraph "Physical Memory Zones"
        DMA["ZONE_DMA<br/>(0-16 MB)<br/>Legacy DMA"]
        DMA32["ZONE_DMA32<br/>(0-4 GB)<br/>32-bit DMA"]
        NORMAL["ZONE_NORMAL<br/>(4+ GB)<br/>General purpose"]
        MOVABLE["ZONE_MOVABLE<br/>(configurable)<br/>Migration/hotplug"]
    end

    DMA --> DMA32 --> NORMAL --> MOVABLE
```

`lmkd` 守护进程会解析 `/proc/zoneinfo` 来理解每级区域的内存压力。`system/memory/lmkd/lmkd.cpp` 中的解析代码定义了以下结构：

```c
// system/memory/lmkd/lmkd.cpp (from line 308)

/* Fields to parse in /proc/zoneinfo */
enum zoneinfo_zone_field {
    ZI_ZONE_NR_FREE_PAGES = 0,
    ZI_ZONE_MIN,
    ZI_ZONE_LOW,
    ZI_ZONE_HIGH,
    ZI_ZONE_PRESENT,
    ZI_ZONE_NR_FREE_CMA,
    ZI_ZONE_FIELD_COUNT
};

struct zoneinfo_zone {
    union zoneinfo_zone_fields fields;
    int64_t protection[MAX_NR_ZONES];
    int64_t max_protection;
};

struct zoneinfo {
    int node_count;
    struct zoneinfo_node nodes[MAX_NR_NODES];
    int64_t totalreserve_pages;
    int64_t total_inactive_file;
    int64_t total_active_file;
};
```

`totalreserve_pages` 字段是每个区域的 `max_protection + high watermark` 之和，代表内核为其自身运行而预留的最小内存量。这对于 `lmkd` 计算可用内存至关重要。

### 8.1.5 Zygote 与写时复制

Zygote 进程是 Android 内存效率的核心。每个应用进程都是从 Zygote fork 而来，而 Zygote 预加载了全部 Android 框架（约 100 MB 以上的类库、资源和原生代码）。得益于写时复制（CoW），所有这些物理页面在 Zygote 和每个 fork 出来的应用进程之间都是共享的，直到它们被修改为止。

```mermaid
graph TD
    subgraph "Zygote Fork and CoW"
        Zygote["Zygote Process<br/>~150 MB loaded<br/>Framework classes<br/>Boot image<br/>Shared libraries"]

        App1["App Process 1<br/>Shares Zygote pages<br/>+ 30 MB private"]
        App2["App Process 2<br/>Shares Zygote pages<br/>+ 45 MB private"]
        App3["App Process 3<br/>Shares Zygote pages<br/>+ 20 MB private"]
    end

    subgraph "Physical Memory"
        Shared["Shared Pages (~100 MB)<br/>Framework classes<br/>Boot image<br/>(read-only, shared by all)"]
        CoW1["CoW Pages (App 1)<br/>Modified framework data<br/>~10 MB"]
        CoW2["CoW Pages (App 2)<br/>Modified framework data<br/>~15 MB"]
        CoW3["CoW Pages (App 3)<br/>Modified framework data<br/>~5 MB"]
        Private1["Private Pages (App 1)<br/>App-specific heap<br/>~20 MB"]
        Private2["Private Pages (App 2)<br/>App-specific heap<br/>~30 MB"]
        Private3["Private Pages (App 3)<br/>App-specific heap<br/>~15 MB"]
    end

    Zygote -->|"fork()"| App1
    Zygote -->|"fork()"| App2
    Zygote -->|"fork()"| App3

    App1 --> Shared
    App2 --> Shared
    App3 --> Shared

    App1 --> CoW1
    App1 --> Private1
    App2 --> CoW2
    App2 --> Private2
    App3 --> CoW3
    App3 --> Private3

    style Shared fill:#44cc44,color:#000
```

如果没有 Zygote 和 CoW，那三个应用中的每一个都需要自己的一份框架副本，这会使共享代码的内存消耗增长至三倍。而使用 CoW 时，物理内存开销如下：

- **不使用 CoW**： 3 x 150 MB = 450 MB（框架）+ 95 MB（私有）= 总共 545 MB
- **使用 CoW**： 100 MB（共享）+ 30 MB（CoW 页面）+ 95 MB（私有）= 总共 225 MB

在 Android 设备上通常运行的 20 到 40 个进程中，这种差异会被成倍放大。

### 8.1.6 内存回收机制

当内存压力增大时，内核会采用多种机制来回收内存：

```mermaid
flowchart TD
    Pressure["Memory Pressure<br/>Detected"] --> Watermark{"Below which<br/>watermark?"}

    Watermark -->|"HIGH"| kswapd["kswapd (background)<br/>Scans inactive lists<br/>Evicts file pages<br/>Swaps anon pages"]

    Watermark -->|"LOW"| DirectRecl["Direct Reclaim<br/>(synchronous, blocking)<br/>Allocating process waits<br/>Scans all LRU lists"]

    Watermark -->|"MIN"| OOM["OOM Killer<br/>(last resort)<br/>Kernel selects victim<br/>Based on oom_score"]

    kswapd --> FileEvict["File page eviction<br/>(clean: discard<br/>dirty: writeback first)"]
    kswapd --> AnonSwap["Anonymous swap<br/>(compress to zRAM)"]
    kswapd --> SlabShrink["Slab shrinking<br/>(dentry/inode caches)"]

    DirectRecl --> FileEvict
    DirectRecl --> AnonSwap
    DirectRecl --> SlabShrink

    Note1["Android adds: lmkd kills<br/>processes before OOM killer<br/>is needed"]

    style OOM fill:#cc2222,color:#fff
    style Note1 fill:#ffcc00,color:#000
```

页面回收算法使用两个关键指标：

- **非活跃比率（Inactive ratio）**： 根据访问模式，页面从活跃链表降级到非活跃链表。最近未被访问的页面更有可能被逐出。
- **扫描优先级（Scan priority）**： 更高的优先级意味着每个回收周期会扫描更多的页面。直接回收（Direct Reclaim）使用比 kswapd 更高的优先级。

### 8.1.7 页面缓存

Linux 页面缓存（Page Cache）会将最近读取的文件数据保留在内存中。在 Android 上，这一点尤其重要，原因如下：

1. **应用启动速度** 依赖于 APK 内容（DEX、资源文件、原生库）是否已在页面缓存中。
2. **页面缓存是可回收的（Evictable）** —— 内核在内存压力下会回收这些页面，这也是为什么文件缓存大小会被纳入 `lmkd` 的终止决策因素。
3. **活跃链表与非活跃链表** —— 内核维护 LRU 链表来决定应优先逐出哪些页面。`lmkd` 通过 `/proc/meminfo` 读取这些信息：

```c
// system/memory/lmkd/lmkd.cpp (enum meminfo_field, from line 399)
enum meminfo_field {
    MI_NR_FREE_PAGES = 0,
    MI_CACHED,
    MI_SWAP_CACHED,
    MI_BUFFERS,
    MI_SHMEM,
    MI_UNEVICTABLE,
    MI_TOTAL_SWAP,
    MI_FREE_SWAP,
    MI_ACTIVE_ANON,
    MI_INACTIVE_ANON,
    MI_ACTIVE_FILE,
    MI_INACTIVE_FILE,
    MI_SRECLAIMABLE,
    MI_SUNRECLAIM,
    MI_KERNEL_STACK,
    MI_PAGE_TABLES,
    // ...
    MI_FIELD_COUNT
};
```

---
## 8.2 低内存杀手守护进程（lmkd）

低内存杀手守护进程是负责在内存压力下保持 Android 系统响应的核心用户空间组件。当物理内存不足时，lmkd 会在系统进入不可恢复的内存不足（OOM）状态之前，选择并终止进程以释放内存。

**源目录**：`system/memory/lmkd/`

| 文件 | 用途 |
|---|---|
| `lmkd.cpp` | 主守护进程实现（约 3400 行） |
| `lmkd.rc` | init 服务定义 |
| `lmkd.h`（位于 `include/` 内） | 命令协议定义 |
| `reaper.cpp` / `reaper.h` | 使用 `process_mrelease()` 进行异步进程回收 |
| `watchdog.cpp` / `watchdog.h` | 用于检测 lmkd 挂起的看门狗定时器 |
| `statslog.cpp` / `statslog.h` | 终止事件的统计日志记录 |
| `libpsi/psi.cpp` | PSI（Pressure Stall Information，压力停滞信息）监控接口 |

### 8.2.1 历史背景：从内核驱动到用户空间守护进程

Android 最初使用一个内核内的低内存杀手（LMK）驱动，位于 `drivers/staging/android/lowmemorykiller.c`。该内核驱动通过钩入内核的 shrink 回调机制来工作。当内存降至配置的阈值以下时，驱动会遍历进程列表，并终止 `oom_adj_score` 超过阈值且最高的进程。

迁移到用户空间守护进程（lmkd）有几个原因：

1.  **暂存区驱动被移除**：内核社区已将 LMK 驱动从暂存树中移除。
2.  **灵活性**：用户空间守护进程可以独立于内核进行更新。
3.  **PSI 集成**：现代内核中的压力停滞信息（PSI）框架提供了比旧的 vmpressure 事件更好的内存压力信号。
4.  **更好的终止策略**：用户空间可以访问更多的进程元数据。

代码仍会检查旧的内核接口：

```c
// system/memory/lmkd/lmkd.cpp (lines 86-87, 155)
#define INKERNEL_MINFREE_PATH "/sys/module/lowmemorykiller/parameters/minfree"
#define INKERNEL_ADJ_PATH "/sys/module/lowmemorykiller/parameters/adj"

/* default to old in-kernel interface if no memory pressure events */
static bool use_inkernel_interface = true;
static bool has_inkernel_module;
```

### 8.2.2 lmkd 服务配置

守护进程由 Android 的 init 系统通过其 `.rc` 文件启动：

```
# system/memory/lmkd/lmkd.rc (lines 1-8)
service lmkd /system/bin/lmkd
    class core
    user lmkd
    group lmkd system readproc
    capabilities DAC_OVERRIDE KILL IPC_LOCK SYS_NICE SYS_RESOURCE
    critical
    socket lmkd seqpacket+passcred 0660 system system
    task_profiles ServiceCapacityLow
```

此配置的关键方面：

*   **`class core`**：lmkd 在核心服务类中启动，这意味着它在引导早期启动。
*   **`user lmkd`**：以专用用户身份运行，以确保安全隔离。
*   **`capabilities`**：需要 `CAP_KILL` 来终止进程，`CAP_DAC_OVERRIDE` 来写入 `/proc/[pid]/oom_score_adj`，以及 `CAP_SYS_RESOURCE` 来进行资源调整。
*   **`critical`**：如果 lmkd 崩溃，系统将重新启动（它至关重要）。
*   **`socket lmkd`**：创建一个 Unix 域套接字，用于与 ActivityManagerService 通信。
*   **重新初始化触发器**：`.rc` 文件中包含属性触发器（第 10-72 行），当实验标志通过 `persist.device_config.lmkd_native.*` 属性更改时，会重新初始化 lmkd。

### 8.2.3 通信协议

lmkd 通过 Unix 域套接字与框架（主要是 ActivityManagerService 中的 `ProcessList.java`）通信。协议在 `include/lmkd.h` 中定义：

```c
// system/memory/lmkd/include/lmkd.h (lines 29-42)
enum lmk_cmd {
    LMK_TARGET = 0,         /* Associate minfree with oom_adj_score */
    LMK_PROCPRIO,           /* Register a process and set its oom_adj_score */
    LMK_PROCREMOVE,         /* Unregister a process */
    LMK_PROCPURGE,          /* Purge all registered processes */
    LMK_GETKILLCNT,         /* Get number of kills */
    LMK_SUBSCRIBE,          /* Subscribe for asynchronous events */
    LMK_PROCKILL,           /* Unsolicited msg to subscribed clients on proc kills */
    LMK_UPDATE_PROPS,       /* Reinit properties */
    LMK_STAT_KILL_OCCURRED, /* Unsolicited msg for statsd logging */
    LMK_START_MONITORING,   /* Start psi monitoring if skipped earlier */
    LMK_BOOT_COMPLETED,     /* Notify LMKD boot is completed */
    LMK_PROCS_PRIO,         /* Register processes and set the same oom_adj_score */
};
```

正常运行期间的消息流：

```mermaid
sequenceDiagram
    participant AMS as ActivityManagerService (ProcessList.java)
    participant LMKD as lmkd daemon
    participant Kernel as Linux Kernel

    AMS->>LMKD: LMK_TARGET (set minfree levels)
    AMS->>LMKD: LMK_PROCPRIO (register process, set oom_adj)
    AMS->>LMKD: LMK_SUBSCRIBE (subscribe to kill events)

    Note over Kernel: Memory pressure increases

    Kernel-->>LMKD: PSI event (epoll notification)
    LMKD->>LMKD: Parse /proc/meminfo, /proc/zoneinfo, /proc/vmstat
    LMKD->>LMKD: Calculate memory state, check thresholds
    LMKD->>Kernel: SIGKILL target process (via pidfd_send_signal)
    LMKD->>AMS: LMK_PROCKILL (notify of kill)
    LMKD->>AMS: LMK_STAT_KILL_OCCURRED (kill stats for statsd)

    AMS->>LMKD: LMK_PROCREMOVE (process died)
```

每个数据包以一个网络字节顺序的 `int` 命令代码开头，后跟命令特定的字段。例如，`LMK_PROCPRIO` 数据包携带：

```c
// system/memory/lmkd/include/lmkd.h (lines 106-113)
struct lmk_procprio {
    pid_t pid;
    uid_t uid;
    int oomadj;
    enum proc_type ptype;
};
```

`LMK_PROCS_PRIO` 命令（第 41 行）是一项优化，允许在单个数据包中批量处理多个进程优先级更新，从而减少当许多进程优先级同时更改时（例如在活动转换期间）的套接字往返次数。

### 8.2.4 OOM 调整分数

Android 中的每个进程都有一个 OOM 调整分数（`oom_adj_score`），表示其重要性。更低的分数意味着更高的重要性。lmkd 将此值写入 `/proc/[pid]/oom_score_adj`，并用它来决定首先终止哪些进程。

分数范围定义在 `frameworks/base/services/core/java/com/android/server/am/ProcessList.java` 中：

| 常量 | 值 | 进程类型 |
|---|---|---|
| `NATIVE_ADJ` | -1000 | 原生系统守护进程 |
| `SYSTEM_ADJ` | -900 | system_server |
| `PERSISTENT_PROC_ADJ` | -800 | 持久系统进程 |
| `PERSISTENT_SERVICE_ADJ` | -700 | 持久服务 |
| `FOREGROUND_APP_ADJ` | 0 | 当前可见的前台应用 |
| `VISIBLE_APP_ADJ` | 100 | 可见但未聚焦的活动 |
| `PERCEPTIBLE_APP_ADJ` | 200 | 用户可感知（例如播放音频） |
| `PERCEPTIBLE_LOW_APP_ADJ` | 250 | 低优先级可感知 |
| `BACKUP_APP_ADJ` | 300 | 执行备份 |
| `HEAVY_WEIGHT_APP_ADJ` | 400 | 重量级后台进程 |
| `SERVICE_ADJ` | 500 | 运行服务 |
| `HOME_APP_ADJ` | 600 | 启动器应用 |
| `PREVIOUS_APP_ADJ` | 700 | 上一个前台应用 |
| `SERVICE_B_ADJ` | 800 | B 列表服务 |
| `CACHED_APP_MIN_ADJ` | 900 | 最小缓存（空）进程分数 |
| `CACHED_APP_LMK_FIRST_ADJ` | 950 | 第一个要终止的缓存进程 |
| `CACHED_APP_MAX_ADJ` | 999 | 最大缓存进程分数 |

```mermaid
graph LR
    subgraph "OOM Adjustment Score Spectrum"
        direction LR
        A["-1000<br/>NATIVE"] --> B["-900<br/>SYSTEM"] --> C["-800<br/>PERSISTENT"]
        C --> D["0<br/>FOREGROUND"] --> E["100<br/>VISIBLE"]
        E --> F["200<br/>PERCEPTIBLE"] --> G["500<br/>SERVICE"]
        G --> H["700<br/>PREVIOUS"] --> I["900-999<br/>CACHED"]
    end

    style A fill:#00aa00,color:#fff
    style D fill:#88cc00,color:#000
    style I fill:#ff4444,color:#fff
```

lmkd 维护一个按 OOM 分数排序的双向链表，以快速找到最高分数（最不重要）的进程：

```c
// system/memory/lmkd/lmkd.cpp (struct proc line 530; pidhash/procadjslot_list line 547+)
struct proc {
    struct adjslot_list asl;
    int pid;
    int pidfd;
    uid_t uid;
    int oomadj;
    pid_t reg_pid;
    bool valid;
    struct proc *pidhash_next;
};

#define PIDHASH_SZ 1024
static struct proc *pidhash[PIDHASH_SZ];
#define pid_hashfn(x) ((((x) >> 8) ^ (x)) & (PIDHASH_SZ - 1))

#define ADJTOSLOT(adj) ((adj) + -OOM_SCORE_ADJ_MIN)
#define ADJTOSLOT_COUNT (ADJTOSLOT(OOM_SCORE_ADJ_MAX) + 1)
static struct adjslot_list procadjslot_list[ADJTOSLOT_COUNT];
```

`procadjslot_list` 是一个包含 2001 个槽位的数组（从 -1000 到 +1000），每个槽位是一个具有该 OOM 分数的进程链表。这使得可以通过从槽位 2000 向后扫描，以 O(1) 的复杂度查找最高分数进程。

### 8.2.5 基于 PSI 的终止触发器

现代 lmkd 使用内核的压力停滞信息（PSI）框架作为其终止决策的主要触发器。PSI 衡量任务因等待内存资源而停滞的时间百分比。

PSI 接口通过 `/proc/pressure/memory` 访问，该文件报告：

```
some avg10=0.00 avg60=0.00 avg300=0.00 total=0
full avg10=0.00 avg60=0.00 avg300=0.00 total=0
```

*   **`some`**：至少有一个任务因内存而停滞。
*   **`full`**：所有非空闲任务同时因内存而停滞。

lmkd 在三个压力级别注册 PSI 监视器：

```c
// system/memory/lmkd/lmkd.cpp (enum vmpressure_level line 166; psi_thresholds line 231)
enum vmpressure_level {
    VMPRESS_LEVEL_LOW = 0,
    VMPRESS_LEVEL_MEDIUM,
    VMPRESS_LEVEL_CRITICAL,
    VMPRESS_LEVEL_COUNT
};

static struct psi_threshold psi_thresholds[VMPRESS_LEVEL_COUNT] = {
    { PSI_SOME, 70 },    /* 70ms out of 1sec for partial stall */
    { PSI_SOME, 100 },   /* 100ms out of 1sec for partial stall */
    { PSI_FULL, 70 },    /* 70ms out of 1sec for complete stall */
};
```

PSI 监视器库（`system/memory/lmkd/libpsi/psi.cpp`）向内核注册触发器：

```c
// system/memory/lmkd/libpsi/psi.cpp (lines 36-83)
int init_psi_monitor(enum psi_stall_type stall_type, int threshold_us,
                     int window_us, enum psi_resource resource) {
    int fd;
    char buf[256];

    fd = TEMP_FAILURE_RETRY(open(psi_resource_file[resource],
                                 O_WRONLY | O_CLOEXEC));
    if (fd < 0) {
        ALOGE("No kernel psi monitor support (errno=%d)", errno);
        return -1;
    }

    // Write trigger: "some 70000 1000000" means
    // "notify when 'some' stall exceeds 70ms in a 1000ms window"
    snprintf(buf, sizeof(buf), "%s %d %d",
             stall_type_name[stall_type], threshold_us, window_us);

    write(fd, buf, strlen(buf) + 1);
    return fd;  // fd can be added to epoll
}
```

返回的文件描述符被添加到 lmkd 的 epoll 集合中。当内核检测到在窗口内内存停滞时间超过阈值时，会在该 fd 上触发一个 `EPOLLPRI` 事件。

### 8.2.6 终止决策逻辑

当 PSI 事件触发时，lmkd 进入其终止决策循环。该逻辑考虑多个因素：

```mermaid
flowchart TD
    A[PSI Event Received] --> B["Parse /proc/meminfo<br/>/proc/zoneinfo<br/>/proc/vmstat"]
    B --> C{"Check kill<br/>timeout"}
    C -->|Still waiting| D["Skip - previous kill<br/>not yet effective"]
    C -->|Timeout expired| E{"Evaluate memory<br/>conditions"}

    E --> F{"Thrashing?<br/>workingset_refault<br/>change > threshold"}
    E --> G{"Low swap?<br/>free_swap < threshold"}
    E --> H{"Low memory?<br/>free < minfree level"}
    E --> I{"Direct reclaim<br/>stalled?"}

    F --> J["Determine min_score_adj<br/>based on pressure level"]
    G --> J
    H --> J
    I --> J

    J --> K[find_and_kill_process]
    K --> L{kill_heaviest_task?}
    L -->|Yes| M["Kill process with<br/>highest RSS at<br/>or above min_score_adj"]
    L -->|No| N["Kill process with<br/>highest oom_adj at<br/>or above min_score_adj"]

    M --> O["Send SIGKILL via<br/>pidfd_send_signal"]
    N --> O
    O --> P["Reaper thread calls<br/>process_mrelease"]
    P --> Q["Log kill stats,<br/>notify AMS"]
```

终止原因在代码中枚举：

```c
// system/memory/lmkd/statslog.h (lines 69-85)
enum kill_reasons {
    NONE = -1,
    PRESSURE_AFTER_KILL = 0,
    NOT_RESPONDING,
    LOW_SWAP_AND_THRASHING,
    LOW_MEM_AND_SWAP,
    LOW_MEM_AND_THRASHING,
    DIRECT_RECL_AND_THRASHING,
    LOW_MEM_AND_SWAP_UTIL,
    LOW_FILECACHE_AFTER_THRASHING,
    LOW_MEM,
    DIRECT_RECL_STUCK,
    KILL_REASON_COUNT
};
```

可用内存的计算很微妙。lmkd 计算“易用”内存，它考虑了文件缓存的可淘汰性和交换压缩：

```c
// system/memory/lmkd/lmkd.cpp (calc_easy_available_memory, around line 2007)
mi->field.easy_available = mi->field.nr_free_pages;
if (relaxed_available_memory && swap_compression_ratio) {
    mi->field.easy_available += mi->field.active_file
                              + mi->field.inactive_file;
    mi->field.easy_available -= mi->field.dirty;

    int64_t anon_pages = mi->field.active_anon + mi->field.inactive_anon;
    mi->field.easy_available +=
        (swap_compression_ratio - swap_compression_ratio_div)
        * anon_pages / swap_compression_ratio;
} else {
    mi->field.easy_available += mi->field.inactive_file;
}
```

此计算认识到：

*   空闲页立即可用。
*   文件支持的页（活动和非活动）可以被淘汰以回收内存。
*   脏页需要首先写回，因此会被减去。
*   匿名页可以被交换，但 zRAM 压缩意味着它们只释放原始大小的 `(1 - 1/compression_ratio)`。

### 8.2.7 完整的终止决策状态机

`lmkd.cpp` 中的完整 PSI 事件处理程序（`__mp_event_psi`）实现了一个复杂的状态机，在决定是否终止之前评估多个内存条件：

```c
// system/memory/lmkd/lmkd.cpp (__mp_event_psi, from line 2773, abbreviated)
static void __mp_event_psi(enum event_source source,
                           union psi_event_data data,
                           uint32_t events,
                           struct polling_params *poll_params) {
    static int64_t init_ws_refault;
    static int64_t prev_workingset_refault;
    static int64_t base_file_lru;
    static bool killing;
    static int thrashing_limit = thrashing_limit_pct;
    static struct wakeup_info wi;
    static int max_thrashing = 0;

    union meminfo mi;
    union vmstat vs;
    struct psi_data psi_data;
    int64_t thrashing = 0;
    bool swap_is_low = false;
    enum kill_reasons kill_reason = NONE;
    // ...

    // Step 1: Rate-limit based on pending kills
    bool kill_pending = is_kill_pending();
    if (kill_pending && (kill_timeout_ms == 0 ||
        get_time_diff_ms(&last_kill_tm, &curr_tm)
            < static_cast<long>(kill_timeout_ms))) {
        wi.skipped_wakeups++;
        goto no_kill;
    }

    // Step 2: Parse all memory state
    vmstat_parse(&vs);
    meminfo_parse(&mi);

    // Step 3: Calculate thrashing percentage
    thrashing = (workingset_refault_file - init_ws_refault) * 100
                / (base_file_lru + 1);
    thrashing += prev_thrash_growth;

    // Step 4: Check swap levels
    swap_is_low = get_free_swap(&mi) < swap_low_threshold;

    // Step 5: Identify reclaim state
    in_direct_reclaim = vs.field.pgscan_direct != init_pgscan_direct;
    in_kswapd_reclaim = vs.field.pgscan_kswapd != init_pgscan_kswapd;

    // Step 6: Check watermarks
    wmark = get_lowest_watermark(&mi, &watermarks);

    // Step 7: Determine kill reason based on combined state
    if (cycle_after_kill && wmark < WMARK_LOW) {
        kill_reason = PRESSURE_AFTER_KILL;
    } else if (level == VMPRESS_LEVEL_CRITICAL) {
        kill_reason = NOT_RESPONDING;
    } else if (swap_is_low && thrashing > thrashing_limit_pct) {
        kill_reason = LOW_SWAP_AND_THRASHING;
    } else if (swap_is_low && wmark < WMARK_HIGH) {
        kill_reason = LOW_MEM_AND_SWAP;
    } else if (reclaim == DIRECT_RECLAIM && thrashing > thrashing_limit) {
        kill_reason = DIRECT_RECL_AND_THRASHING;
    } // ... more conditions
}
```

完整的终止决策树：

```mermaid
flowchart TD
    Start[PSI Event] --> ParseState["Parse meminfo,<br/>vmstat, zoneinfo"]
    ParseState --> KillPending{"Previous kill<br/>still pending?"}
    KillPending -->|Yes, within timeout| Skip[Skip this event]
    KillPending -->|No / timeout expired| CalcState["Calculate:<br/>- thrashing %<br/>- swap utilization<br/>- watermark level<br/>- reclaim state"]

    CalcState --> Cond1{"Previous kill<br/>AND watermark<br/>below LOW?"}
    Cond1 -->|Yes| R1["PRESSURE_AFTER_KILL<br/>min_adj from config"]
    Cond1 -->|No| Cond2{"Critical PSI<br/>event?"}

    Cond2 -->|Yes| R2["NOT_RESPONDING<br/>min_adj = 0"]
    Cond2 -->|No| Cond3{"Low swap AND<br/>thrashing > limit?"}

    Cond3 -->|Yes| R3["LOW_SWAP_AND_THRASHING<br/>min_adj = 0"]
    Cond3 -->|No| Cond4{"Low swap AND<br/>low watermark?"}

    Cond4 -->|Yes| R4["LOW_MEM_AND_SWAP<br/>min_adj = 0"]
    Cond4 -->|No| Cond5{"Thrashing AND<br/>low watermark?"}

    Cond5 -->|Yes| R5["LOW_MEM_AND_THRASHING<br/>min_adj = 0"]
    Cond5 -->|No| Cond6{"Direct reclaim<br/>AND thrashing?"}

    Cond6 -->|Yes| R6["DIRECT_RECL_AND_THRASHING<br/>min_adj based on swap util"]
    Cond6 -->|No| Cond7{"High swap<br/>utilization?"}

    Cond7 -->|Yes| R7["LOW_MEM_AND_SWAP_UTIL<br/>min_adj = 0"]
    Cond7 -->|No| Cond8{"Direct reclaim<br/>stuck?"}

    Cond8 -->|Yes| R8["DIRECT_RECL_STUCK<br/>min_adj = 0"]
    Cond8 -->|No| NoKill[No kill needed]

    R1 --> Kill[find_and_kill_process]
    R2 --> Kill
    R3 --> Kill
    R4 --> Kill
    R5 --> Kill
    R6 --> Kill
    R7 --> Kill
    R8 --> Kill

    style R1 fill:#cc4444,color:#fff
    style R2 fill:#cc4444,color:#fff
    style R3 fill:#cc4444,color:#fff
    style R4 fill:#cc4444,color:#fff
    style R5 fill:#cc4444,color:#fff
    style R6 fill:#cc4444,color:#fff
    style R7 fill:#cc4444,color:#fff
    style R8 fill:#cc4444,color:#fff
    style NoKill fill:#44cc44,color:#000
    style Skip fill:#cccc44,color:#000
```

### 8.2.8 水位标记计算

lmkd 计算区域水位标记以了解系统离 OOM 有多近：

```c
// system/memory/lmkd/lmkd.cpp (get_lowest_watermark / calc_zone_watermarks, from line 2711)
enum zone_watermark {
    WMARK_MIN = 0,   // Below min: direct reclaim, risk of OOM
    WMARK_LOW,       // Below low: kswapd is active
    WMARK_HIGH,      // Below high: kswapd may start soon
    WMARK_NONE       // Above all watermarks: healthy
};

struct zone_watermarks {
    long high_wmark;
    long low_wmark;
    long min_wmark;
};

void calc_zone_watermarks(struct zoneinfo *zi,
                          struct zone_watermarks *watermarks) {
    memset(watermarks, 0, sizeof(struct zone_watermarks));

    for (int node_idx = 0; node_idx < zi->node_count; node_idx++) {
        struct zoneinfo_node *node = &zi->nodes[node_idx];
        for (int zone_idx = 0; zone_idx < node->zone_count; zone_idx++) {
            struct zoneinfo_zone *zone = &node->zones[zone_idx];
            if (!zone->fields.field.present) continue;

            watermarks->high_wmark += zone->max_protection
                                    + zone->fields.field.high;
            watermarks->low_wmark  += zone->max_protection
                                    + zone->fields.field.low;
            watermarks->min_wmark  += zone->max_protection
                                    + zone->fields.field.min;
        }
    }
}

static enum zone_watermark get_lowest_watermark(
        union meminfo *mi, struct zone_watermarks *watermarks) {
    int64_t nr_free_pages = mi->field.nr_free_pages
                          - mi->field.cma_free;

    if (nr_free_pages < watermarks->min_wmark) return WMARK_MIN;
    if (nr_free_pages < watermarks->low_wmark) return WMARK_LOW;
    if (nr_free_pages < watermarks->high_wmark) return WMARK_HIGH;
    return WMARK_NONE;
}
```

可视化的水位标记层次结构：

```mermaid
graph TD
    subgraph "Memory Watermark Levels"
        direction TB
        Full["Total Physical RAM"]
        HighW["HIGH Watermark<br/>kswapd might start"]
        LowW["LOW Watermark<br/>kswapd is active"]
        MinW["MIN Watermark<br/>Direct reclaim begins<br/>OOM risk HIGH"]
        Zero["0 free pages<br/>OOM Kill"]
    end

    Full -->|"Free memory decreasing"| HighW
    HighW -->|"Pressure increasing"| LowW
    LowW -->|"Severe pressure"| MinW
    MinW -->|"Critical"| Zero

    style Full fill:#44cc44,color:#000
    style HighW fill:#88cc44,color:#000
    style LowW fill:#cccc44,color:#000
    style MinW fill:#cc8844,color:#000
    style Zero fill:#cc2222,color:#fff
```

### 8.2.9 受害者选择：find_and_kill_process

受害者选择算法从最高 OOM 分数向下迭代：

```c
// system/memory/lmkd/lmkd.cpp (find_and_kill_process, from line 2602)
static int find_and_kill_process(int min_score_adj,
                                 struct kill_info *ki,
                                 union meminfo *mi,
                                 struct wakeup_info *wi,
                                 struct timespec *tm,
                                 struct psi_data *pd) {
    int killed_size = 0;
    bool choose_heaviest_task = kill_heaviest_task;

    for (int i = OOM_SCORE_ADJ_MAX; i >= min_score_adj; i--) {
        struct proc *procp;

        if (!choose_heaviest_task && i <= PERCEPTIBLE_APP_ADJ) {
            // For perceptible processes, always kill heaviest
            // to minimize the number of victims
            choose_heaviest_task = true;
        }

        while (true) {
            procp = choose_heaviest_task ?
                proc_get_heaviest(i) : proc_adj_tail(i);

            if (!procp) break;

            killed_size = kill_one_process(procp, min_score_adj,
                                           ki, mi, wi, tm, pd);
            if (killed_size >= 0) break;
        }
        if (killed_size) break;
    }
    return killed_size;
}
```

双选择策略很重要：

1.  **对于缓存/后台进程** (`oom_adj > PERCEPTIBLE_APP_ADJ`)：在每个分数级别杀死最近添加的进程（`proc_adj_tail`）。这遵循类似 LRU 的顺序。
2.  **对于可感知的进程** (`oom_adj <= 200`)：始终杀死最重的进程（`proc_get_heaviest`），它会为每个候选进程读取 `/proc/[pid]/statm`。这最小化了必须终止的、用户可见进程的数量。

`proc_get_heaviest` 函数：

```c
// system/memory/lmkd/lmkd.cpp (proc_get_heaviest, from line 2294)
static struct proc *proc_get_heaviest(int oomadj) {
    struct adjslot_list *head = &procadjslot_list[ADJTOSLOT(oomadj)];
    struct adjslot_list *curr = head->next;
    struct proc *maxprocp = NULL;
    int maxsize = 0;

    // Optimization: if only one process, skip size lookup
    if ((curr != head) && (curr->next == head)) {
        return (struct proc *)curr;
    }

    while (curr != head) {
        int pid = ((struct proc *)curr)->pid;
        int tasksize = proc_get_size(pid);
        if (tasksize < 0) {
            // Process died, clean up
            struct adjslot_list *next = curr->next;
            pid_remove(pid);
            curr = next;
        } else {
            if (tasksize > maxsize) {
                maxsize = tasksize;
                maxprocp = (struct proc *)curr;
            }
            curr = curr->next;
        }
    }
    return maxprocp;
}
```

### 8.2.10 终止执行：kill_one_process

一旦选择了受害者，就会执行带有广泛安全检查的终止：

```c
// system/memory/lmkd/lmkd.cpp (kill_one_process, from line 2466, abbreviated)
static int kill_one_process(struct proc* procp, int min_oom_score,
                            struct kill_info *ki, union meminfo *mi,
                            struct wakeup_info *wi, struct timespec *tm,
                            struct psi_data *pd) {
    int pid = procp->pid;
    int pidfd = procp->pidfd;
    uid_t uid = procp->uid;
    char buf[pagesize];

    // Safety check 1: verify process is still valid
    if (!procp->valid || !read_proc_status(pid, buf, sizeof(buf))) {
        goto out;
    }

    // Safety check 2: detect PID reuse
    int64_t tgid;
    if (!parse_status_tag(buf, PROC_STATUS_TGID_FIELD, &tgid)) {
        goto out;
    }
    if (tgid != pid) {
        ALOGE("Possible pid reuse detected (pid %d, tgid %" PRId64 ")!",
              pid, tgid);
        goto out;
    }

    // Read RSS and swap for logging
    parse_status_tag(buf, PROC_STATUS_RSS_FIELD, &rss_kb);
    parse_status_tag(buf, PROC_STATUS_SWAP_FIELD, &swap_kb);

    // Hook: allow vendor code to free memory without killing
    result = lmkd_free_memory_before_kill_hook(procp, rss_kb / page_k,
                                                procp->oomadj, /*...*/);
    if (result > 0) {
        ALOGI("Skipping kill; %ld kB freed elsewhere.", result * page_k);
        return result;
    }

    // Execute the kill via the reaper
    start_wait_for_proc_kill(pidfd < 0 ? pid : pidfd);
    kill_result = reaper.kill({ pidfd, pid, uid }, false);

    if (kill_result) {
        stop_wait_for_proc_kill(false);
        goto out;
    }

    // Log the kill
    ALOGI("Kill '%s' (%d), uid %d, oom_score_adj %d "
          "to free %" PRId64 "kB rss, %" PRId64 "kB swap; "
          "reason: %s",
          taskname, pid, uid, procp->oomadj, rss_kb, swap_kb,
          ki->kill_desc);
    killinfo_log(procp, min_oom_score, rss_kb, swap_kb,
                 ki, mi, wi, tm, pd);

    // Notify AMS and statsd
    ctrl_data_write_lmk_kill_occurred((pid_t)pid, uid, rss_kb);
    stats_write_lmk_kill_occurred(&kill_st, mem_st);

out:
    pid_remove(pid);
    return result;
}
```

`lmkd_free_memory_before_kill_hook` 是一个供应商钩子，允许 OEM 特定的代码释放内存（例如，通过压缩特定缓存或释放 GPU 资源），而无需实际终止进程。如果钩子释放了足够的内存，则完全跳过终止。

### 8.2.11 看门狗终止路径

当 lmkd 的主事件循环挂起时（由看门狗定时器检测到），看门狗线程会执行自己的紧急终止：

```c
// system/memory/lmkd/lmkd.cpp (watchdog_callback, from line 2354)
static void watchdog_callback() {
    int prev_pid = 0;

    ALOGW("lmkd watchdog timed out!");
    for (int oom_score = OOM_SCORE_ADJ_MAX; oom_score >= 0;) {
        struct proc target;

        if (!find_victim(oom_score, prev_pid, target)) {
            oom_score--;
            prev_pid = 0;
            continue;
        }

        if (target.valid &&
            reaper.kill({ target.pidfd, target.pid, target.uid },
                        true /* synchronous */) == 0) {
            ALOGW("lmkd watchdog killed process %d, oom_score_adj %d",
                  target.pid, oom_score);
            pid_invalidate(target.pid);
            break;
        }
        prev_pid = target.pid;
    }
}
```

看门狗终止是**同步的**（注意 `reaper.kill()` 的 `true` 参数），这意味着它会阻塞直到 `pidfd_send_signal(SIGKILL)` 完成。这是因为看门狗线程无法使用异步回收队列（处理队列完成的主线程已挂起）。看门狗还使用 `pid_invalidate()` 而不是 `pid_remove()`，因为后者只能安全地从主线程调用。

### 8.2.12 抖动检测

lmkd 通过监控来自 `/proc/vmstat` 的 `workingset_refault` 计数器来检测内存抖动：

```c
// system/memory/lmkd/lmkd.cpp (enum vmstat_field, from line 479)
enum vmstat_field {
    VS_FREE_PAGES,
    VS_INACTIVE_FILE,
    VS_ACTIVE_FILE,
    VS_WORKINGSET_REFAULT,
    VS_WORKINGSET_REFAULT_FILE,
    VS_PGSCAN_KSWAPD,
    VS_PGSCAN_DIRECT,
    VS_PGSCAN_DIRECT_THROTTLE,
    VS_PGREFILL,
    VS_FIELD_COUNT
};
```

`workingset_refault` 是一个最近从页面缓存中淘汰、现在又被调入的页面——这是系统正在抖动的强烈信号。抖动百分比是相对于页面扫描来计算的，并与可配置的阈值进行比较：

| 属性 | 默认值 | 低 RAM 默认值 |
|---|---|---|
| `ro.lmk.thrashing_limit` | 100 | 30 |
| `ro.lmk.thrashing_limit_decay` | 10 | 50 |
| `ro.lmk.thrashing_limit_critical` | (推导) | (推导) |

### 8.2.13 回收器：异步进程终止

当 lmkd 决定终止一个进程时，实际的终止操作由一组回收器线程执行。这种设计将终止决策与从被终止的进程中回收内存可能缓慢的过程解耦。

`Reaper` 类（`system/memory/lmkd/reaper.h` 和 `reaper.cpp`）管理一个线程池：

```c
// system/memory/lmkd/reaper.h (lines 23-60)
class Reaper {
public:
    struct target_proc {
        int pidfd;
        int pid;
        uid_t uid;
    };
private:
    std::mutex mutex_;
    std::condition_variable cond_;
    std::vector<struct target_proc> queue_;
    int active_requests_;
    int comm_fd_;
    int thread_cnt_;
    pthread_t* thread_pool_;
    bool debug_enabled_;
    // ...
};
```

回收器线程的主循环：

1.  出队一个终止请求。
2.  通过 `pidfd_send_signal()` 发送 SIGKILL——使用 pidfd 来避免 PID 回收竞态条件。
3.  调整正在死亡的进程的 cgroups 和优先级，以加速内存回收。
4.  调用 `process_mrelease()`——这是一个 Linux 系统调用（编号 448），触发从正在死亡的进程的同步内存回收。

```c
// system/memory/lmkd/reaper.cpp (lines 46-48, 91-137)
static int process_mrelease(int pidfd, unsigned int flags) {
    return syscall(__NR_process_mrelease, pidfd, flags);
}

static void* reaper_main(void* param) {
    Reaper *reaper = static_cast<Reaper*>(param);
    // ...
    for (;;) {
        target = reaper->dequeue_request();

        if (pidfd_send_signal(target.pidfd, SIGKILL, NULL, 0)) {
            reaper->notify_kill_failure(target.pid);
            goto done;
        }

        set_process_group_and_prio(target.uid, target.pid,
            {"CPUSET_SP_FOREGROUND", "SCHED_SP_FOREGROUND"},
            ANDROID_PRIORITY_NORMAL);

        if (process_mrelease(target.pidfd, 0)) {
            ALOGE("process_mrelease %d failed: %s",
                  target.pid, strerror(errno));
        }
done:
        close(target.pidfd);
        reaper->request_complete();
    }
}
```

`process_mrelease()` 系统调用很重要，因为没有它，被终止进程的内存会作为 `exit_mmap()` 的一部分被内核懒惰地释放。有了 `process_mrelease()`，调用线程会主动回收正在死亡进程的内存，从而缩短终止决策与实际内存可用之间的时间。

### 8.2.14 看门狗

lmkd 包含一个看门狗定时器（`system/memory/lmkd/watchdog.cpp`），用于检测守护进程何时挂起——这可能造成灾难，因为在内存压力下将不会有进程被终止：

```c
// system/memory/lmkd/watchdog.h (lines 23-39)
class Watchdog {
private:
    int timeout_;                  // 2 seconds (WATCHDOG_TIMEOUT_SEC)
    timer_t timer_;
    std::atomic<bool> timer_created_;
    void (*callback_)();
public:
    Watchdog(int timeout, void (*callback)())
        : timeout_(timeout), timer_created_(false), callback_(callback) {}
    bool init();
    bool start();
    bool stop();
    bool create_timer(sigset_t &sigset);
    void bite() const { if (callback_) callback_(); }
};
```

看门狗使用一个 `CLOCK_MONOTONIC` 定时器，并通过 `SIGALRM` 传递。如果 lmkd 的主事件循环未能在 2 秒超时内解除看门狗，看门狗就会触发——通常会导致中止或记录诊断信息。

### 8.2.15 可配置属性

lmkd 从系统属性中读取配置，还可以进行实验覆盖：

```c
// system/memory/lmkd/lmkd.cpp (lines 108-110)
#define GET_LMK_PROPERTY(type, name, def) \
    property_get_##type("persist.device_config.lmkd_native." name, \
        property_get_##type("ro.lmk." name, def))
```

关键属性：

| 属性 | 默认值 | 说明 |
|---|---|---|
| `ro.lmk.debug` | false | 启用详细终止日志记录 |
| `ro.lmk.kill_heaviest_task` | false | 按 RSS（Resident Set Size）而非 oom_adj 来终止 |
| `ro.lmk.kill_timeout_ms` | 0 | 两次终止之间的最小时间 |
| `ro.lmk.use_minfree_levels` | false | 使用传统的 minfree 阈值 |
| `ro.lmk.psi_partial_stall_ms` | 70（低 RAM 设备为 200） | PSI some 停滞阈值 |
| `ro.lmk.psi_complete_stall_ms` | 700 | PSI full 停滞阈值 |
| `ro.lmk.psi_window_size_ms` | 1000 | PSI 监控窗口 |
| `ro.lmk.swap_free_low_percentage` | 10 | 低交换空间阈值 |
| `ro.lmk.thrashing_limit` | 100（低 RAM 设备为 30） | 抖动百分比阈值 |
| `ro.lmk.swap_compression_ratio` | 1 | 预期的 zRAM 压缩比 |
| `ro.lmk.filecache_min_kb` | 0 | 要维持的最小文件缓存 |
| `ro.lmk.direct_reclaim_threshold_ms` | 0 | 直接回收停滞阈值 |

### 8.2.16 事件循环架构

lmkd 的主事件循环使用 `epoll` 在多个事件源之间进行多路复用：

```c
// system/memory/lmkd/lmkd.cpp (MAX_EPOLL_EVENTS, from line 289)
/*
 * 1 ctrl listen socket, 3 ctrl data socket, 3 memory pressure levels,
 * 1 lmk events + 1 fd to wait for process death
 * + 1 fd to receive kill failure notifications
 * + 1 fd to receive memevent_listener notifications
 */
#define MAX_EPOLL_EVENTS (1 + MAX_DATA_CONN + VMPRESS_LEVEL_COUNT \
                          + 1 + 1 + 1 + 1)
```

```mermaid
graph TD
    subgraph "lmkd Event Loop (epoll)"
        EPoll["epoll_wait()"]

        subgraph "Event Sources"
            CtrlSock["Control socket<br/>(AMS connection)"]
            DataSock1["Data socket 1<br/>(AMS commands)"]
            DataSock2["Data socket 2<br/>(init)"]
            DataSock3["Data socket 3<br/>(tests)"]
            PSI_Low["PSI Low<br/>(some 70ms/1s)"]
            PSI_Med["PSI Medium<br/>(some 100ms/1s)"]
            PSI_Crit["PSI Critical<br/>(full 70ms/1s)"]
            KillDone["pidfd<br/>(kill complete)"]
            KillFail["Reaper pipe<br/>(kill failure)"]
            MemEvent["memevent_listener<br/>(BPF events)"]
        end
    end

    CtrlSock -->|EPOLLIN| EPoll
    DataSock1 -->|EPOLLIN| EPoll
    DataSock2 -->|EPOLLIN| EPoll
    DataSock3 -->|EPOLLIN| EPoll
    PSI_Low -->|EPOLLPRI| EPoll
    PSI_Med -->|EPOLLPRI| EPoll
    PSI_Crit -->|EPOLLPRI| EPoll
    KillDone -->|EPOLLIN| EPoll
    KillFail -->|EPOLLIN| EPoll
    MemEvent -->|EPOLLIN| EPoll

    EPoll --> Handler["Event handler<br/>dispatch"]
    Handler --> CmdH["ctrl_command_handler()"]
    Handler --> PsiH["__mp_event_psi()"]
    Handler --> KillH["kill_done_handler()"]
    Handler --> FailH["kill_fail_handler()"]
```

在收到 PSI 事件后，lmkd 进入轮询模式，以较短的间隔定期重新检查内存条件：

| 常量 | 值 | 用途 |
|---|---|---|
| `PSI_POLL_PERIOD_SHORT_MS` | 10 ms | 高压力期间的轮询间隔 |
| `PSI_POLL_PERIOD_LONG_MS` | 100 ms | 中等压力期间的轮询间隔 |
| `DEFAULT_PSI_WINDOW_SIZE_MS` | 1000 ms | PSI 监视器窗口大小 |

这种轮询是必要的，因为 PSI 事件是频率受限的（每个窗口最多一个），但内存状况可能在窗口内迅速变化。

### 8.2.17 BPF 内存事件集成

现代 lmkd 与内核的 BPF（Berkeley Packet Filter）子系统集成，以接收更精细的内存事件。`memevent_listener` 跟踪直接回收和 kswapd 活动：

```c
// system/memory/lmkd/lmkd.cpp (line 190)
static std::unique_ptr<android::bpf::memevents::MemEventListener>
    memevent_listener(nullptr);
static struct timespec direct_reclaim_start_tm;
static struct timespec kswapd_start_tm;
```

BPF 程序在引导完成后加载：

```c
// system/memory/lmkd/lmkd.cpp (LMK_BOOT_COMPLETED handler)
case LMK_BOOT_COMPLETED:
    // Initialize the memevent listener after boot is completed
    // to prevent waiting for BPF programs to be loaded
    init_memevent();
    boot_completed_handled = true;
    break;
```

这种 BPF 集成提供了比解析 `/proc/vmstat` 计数器更准确的回收检测，因为计数器可能会在轮询间隔之间遗漏短暂的回收活动突发。

### 8.2.18 交换空间利用率计算

lmkd 计算交换空间利用率，以检测交换子系统何时变得饱和：

```c
// system/memory/lmkd/lmkd.cpp (calc_swap_utilization, from line 2756)
static int calc_swap_utilization(union meminfo *mi) {
    int64_t swap_used = mi->field.total_swap - get_free_swap(mi);
    int64_t total_swappable = mi->field.active_anon
                            + mi->field.inactive_anon
                            + mi->field.shmem + swap_used;
    return total_swappable > 0 ? (swap_used * 100) / total_swappable : 0;
}
```

此计算表示可交换内存已经被交换的百分比。高利用率（可通过 `ro.lmk.swap_util_max` 配置）表明系统剩余容量有限，无法换出页面，从而使终止变得更加紧迫。
## 8.3 控制组与内存统计

Android 使用 Linux 控制组（cgroups）将进程组织成层级结构的分组，用于资源管理和统计。内存控制组（memcg）对于跟踪每应用内存使用情况并执行软限制尤其重要。

### 8.3.1 控制组版本

Android 同时支持控制组 v1 和控制组 v2。lmkd 代码会检测正在使用哪个版本：

```c
// system/memory/lmkd/statslog.h (lines 33-37)
enum class MemcgVersion {
    kNotFound,
    kV1,
    kV2,
};

MemcgVersion memcg_version();
```

在现代 Android（Android 12+）上，控制组 v2 是首选。控制组层级结构在引导期间由 init 配置：

```
/dev/memcg/                          # cgroup v1 memory controller mount
/dev/memcg/apps/                     # All app processes
/dev/memcg/apps/uid_<uid>/           # Per-UID groups
/dev/memcg/apps/uid_<uid>/pid_<pid>/ # Per-process groups
/dev/memcg/system/                   # System processes

# cgroup v2 (unified hierarchy)
/sys/fs/cgroup/                      # Unified cgroup v2 mount
```

### 8.3.2 进程分组分配

当活动管理器服务（ActivityManagerService）通过 `LMK_PROCPRIO` 向 lmkd 注册一个进程时，lmkd 会将该进程分配到适当的控制组，并设置其内存软限制：

```c
// system/memory/lmkd/lmkd.cpp (register_oom_adj_proc, from line 1149)
static void register_oom_adj_proc(const struct lmk_procprio& proc,
                                   struct ucred* cred) {
    char val[20];
    int soft_limit_mult;

    if (proc.ptype == PROC_TYPE_APP && per_app_memcg) {
        if (proc.oomadj >= 900) {
            soft_limit_mult = 0;
        } else if (proc.oomadj >= 800) {
            soft_limit_mult = 0;
        } else if (proc.oomadj >= 700) {
            soft_limit_mult = 0;
        } else if (proc.oomadj >= 600) {
            // Launcher should be perceptible
            soft_limit_mult = 1;
        } else if (proc.oomadj >= 300) {
            soft_limit_mult = 1;
        } else if (proc.oomadj >= 200) {
            soft_limit_mult = 8;      // 64 MB
        } else if (proc.oomadj >= 100) {
            soft_limit_mult = 10;     // 80 MB
        } else if (proc.oomadj >= 0) {
            soft_limit_mult = 20;     // 160 MB
        } else {
            // Persistent processes: 512 MB
            soft_limit_mult = 64;
        }

        snprintf(val, sizeof(val), "%d",
                 soft_limit_mult * EIGHT_MEGA);  // EIGHT_MEGA = 1 << 23
        // Write to cgroup memory.soft_limit_in_bytes
        std::string soft_limit_path;
        CgroupGetAttributePathForTask("MemSoftLimit",
                                       proc.pid, &soft_limit_path);
        writefilestring(soft_limit_path.c_str(), val, !is_system_server);
    }
}
```

软限制倍数会转换为实际的内存限制：

| OOM 分数范围 | 软限制倍数 | 有效限制 |
|---|---|---|
| >= 900（已缓存） | 0 | 无限制 |
| >= 700（前一个） | 0 | 无限制 |
| >= 600（桌面） | 1 | 8 MB |
| >= 300（备份） | 1 | 8 MB |
| >= 200（可感知） | 8 | 64 MB |
| >= 100（可见） | 10 | 80 MB |
| >= 0（前台） | 20 | 160 MB |
| < 0（持久化） | 64 | 512 MB |

这些是**软限制**——内核会先尝试从超出其软限制的进程中回收内存，然后再从处于限制之内的进程中回收内存，但如果内存可用，进程仍可以使用更多内存。

### 8.3.3 任务配置文件

Android 通过任务配置文件框架扩展了控制组管理，该框架提供了一个更高级别的 API，用于将进程分配到控制组：

```c
// Used in reaper.cpp (lines 56-65, 98-99)
set_process_group_and_prio(target.uid, target.pid,
    {"CPUSET_SP_FOREGROUND", "SCHED_SP_FOREGROUND"},
    ANDROID_PRIORITY_NORMAL);

// In reaper thread initialization
SetTaskProfiles(tid, {"CPUSET_SP_FOREGROUND"}, true);
```

任务配置文件在 JSON 配置文件中定义：

```
/etc/task_profiles.json          # Profile definitions
/etc/cgroups.json                # Cgroup controller configuration
```

内存子系统常用的任务配置文件：

| 配置文件 | 用途 |
|---|---|
| `ServiceCapacityLow` | 后台服务的低 CPU 容量 |
| `CPUSET_SP_FOREGROUND` | 前台 CPU 集（所有核心） |
| `SCHED_SP_FOREGROUND` | 前台调度组 |
| `HighEnergySaving` | 后台任务的节能执行 |
| `MaxPerformance` | 前台应用的满性能 |

### 8.3.4 内存控制组统计

内存控制组会跟踪每个组的若干计数器：

```
# Per-cgroup memory accounting files (cgroup v1)
memory.usage_in_bytes         # Current memory usage
memory.max_usage_in_bytes     # Peak memory usage
memory.limit_in_bytes         # Hard limit (OOM kill trigger)
memory.soft_limit_in_bytes    # Soft limit (reclaim priority)
memory.stat                   # Detailed statistics
memory.oom_control            # OOM killer settings

# Per-cgroup memory accounting files (cgroup v2)
memory.current                # Current memory usage
memory.high                   # High pressure threshold
memory.max                    # Hard limit
memory.stat                   # Detailed statistics
memory.events                 # OOM and other events
```

`memory.stat` 文件提供了细粒度的分类：

```mermaid
graph TD
    subgraph "memory.stat Breakdown"
        Total["memory.current<br/>(total usage)"]
        Anon["anon<br/>Anonymous pages<br/>(heap, stack)"]
        File["file<br/>File-backed pages<br/>(page cache)"]
        Kernel["kernel<br/>Kernel memory<br/>(slabs, page tables)"]
        Shmem["shmem<br/>Shared memory<br/>(tmpfs, ashmem)"]
        Swap["swap<br/>Swapped out pages"]
    end

    Total --> Anon
    Total --> File
    Total --> Kernel
    Total --> Shmem
    Total --> Swap
```

### 8.3.5 应用类别与冻结器控制组

Android 11 引入了应用冻结器，它使用控制组冻结器控制器挂起后台应用，而不是杀死它们。冻结后的应用不消耗 CPU，但会保留其内存：

```
/sys/fs/cgroup/freezer/                    # Freezer cgroup hierarchy
/sys/fs/cgroup/freezer/frozen/tasks        # Frozen process PIDs
/sys/fs/cgroup/freezer/frozen/freezer.state # "FROZEN" or "THAWED"
```

冻结器与 lmkd 之间的交互非常重要：

1. 当一个应用进入后台，活动管理器服务可能会冻结它。
2. 冻结的应用仍然占用内存——它们的 oom_adj 值很高，这使它们成为 lmkd 查杀的对象。
3. 在杀死一个冻结的应用之前，lmkd 必须先解冻它（冻结的进程无法处理信号）。
4. 如果内存压力严重，lmkd 可能会在未冻结的已缓存应用之前先杀死冻结的应用，因为冻结的应用从定义上讲不会执行有用的工作。

---
## 8.4 zRAM（压缩交换）

Android 使用 zRAM（压缩 RAM 磁盘）作为交换设备，而非传统的基于磁盘的交换。zRAM 在存储之前对内存中的页进行压缩，使系统能够以消耗 CPU 周期进行压缩和解压缩为代价，有效增加可用内存容量。

本节介绍 zRAM 机制本身：内核设备、其分配器（zsmalloc），以及 lmkd 如何推理压缩交换。从 Android 17 开始，zRAM 的*配置和维护*不再驻留在 init 脚本和 `system_server` 中，而是移入新的 `mmd` 守护进程。以下小节中展示的传统 init 脚本设置，可视为 `mmd` 现在驱动的一个机制；第 8.10 节记录了 `mmd` 的所有权模型、其 `mmd.zram.*` 属性以及按进程回写。

### 8.4.1 zRAM 架构

```mermaid
graph TD
    subgraph "Physical RAM"
        subgraph "Normal Memory"
            Active["Active pages<br/>(in use)"]
            Inactive["Inactive pages<br/>(candidates for swap)"]
            Free["Free pages"]
        end

        subgraph "zRAM Device"
            Compressed["Compressed pages<br/>(avg ~2:1 ratio)"]
            Metadata["zRAM metadata<br/>(page tables, etc.)"]
        end
    end

    Inactive -->|"kswapd<br/>compresses"| Compressed
    Compressed -->|"page fault<br/>decompresses"| Active

    subgraph "Kernel Swap Subsystem"
        kswapd["kswapd<br/>(background reclaim)"]
        DirectReclaim["Direct reclaim<br/>(synchronous)"]
    end

    kswapd --> Inactive
    DirectReclaim --> Inactive
```

Android 上 zRAM 的关键特性：

- **压缩算法**：LZ4（默认，追求速度）或 ZSTD（压缩比更优，消耗更多 CPU）。
- **典型压缩比**：应用数据为 2:1 至 3:1。
- **zRAM 大小**：通常配置为物理 RAM 的 50%–75%。
- **禁用磁盘交换**：Android 有意避免将闪存用于交换，以延长闪存寿命并避免因慢速 I/O 造成的卡顿。

### 8.4.2 zRAM 配置

以往，zRAM 在引导过程中通过 init 脚本和 `swapon_all` 内建命令进行配置：

```shell
# Legacy init.rc zram configuration (pre-mmd path)
write /sys/block/zram0/comp_algorithm lz4
write /sys/block/zram0/disksize 2147483648   # 2 GB
exec_start swapon_all

# fstab entry
/dev/block/zram0  none  swap  defaults  zramsize=2147483648,zram_backingdev_size=512M
```

在 Android 17 上，当设置了 `mmd.zram.enabled` 时，这项工作将移入 `mmd_setup` 服务：它根据 `mmd.zram.size`（字节数或 RAM 的百分比，默认为 `50%`）确定设备大小，从 `mmd.zram.comp_algorithm` 中选择压缩算法，并以可选的交换优先级调用 `swapon`。在这种模式下，`swapon_all` 内部的 zRAM 设置将变为空操作，并且会忽略旧有的叠加属性 `config_zramWriteback` 和 `ro.zram.*`。以下内核 sysfs 节点仍然存在并报告相同的统计信息；只是写入者变了。第 8.10.2 节将详细介绍 `mmd_setup` 流程。

内核通过 `/sys/block/zram0/` 暴露 zRAM 统计信息：

| 文件 | 内容 |
|---|---|
| `disksize` | 最大未压缩数据大小 |
| `mem_used_total` | 压缩数据实际消耗的内存 |
| `orig_data_size` | 原始（未压缩）数据大小 |
| `compr_data_size` | 压缩数据大小 |
| `mem_limit` | zRAM 的内存限制 |
| `comp_algorithm` | 当前使用的压缩算法 |
| `num_reads` / `num_writes` | I/O 统计信息 |

### 8.4.3 zsmalloc：zRAM 内存分配器

zRAM 使用一种名为 zsmalloc（来自内核 `mm/zsmalloc.c`）的专用内存分配器。像 slab 这样的传统分配器会按页面大小或更大的块进行分配，但这对于 zRAM 所处理的众多小型压缩对象来说会造成内存浪费。

zsmalloc 的特点：

- **大小类**：对象按大小类（32 字节至 4 KB）分组。
- **压缩整理**：可以对部分填充的页面进行整理，以减少碎片。
- **无逐对象元数据**：分配器将元数据与数据页分开存储。
- **跨页存储**：单个 zsmalloc 对象可以跨越多个物理页。

```mermaid
graph TD
    subgraph "zsmalloc Internals"
        subgraph "Size Class 256 bytes"
            Page1["Physical Page 0<br/>16 objects"]
            Page2["Physical Page 1<br/>12 objects + 1 free"]
        end

        subgraph "Size Class 512 bytes"
            Page3["Physical Page 2<br/>8 objects"]
            Page4["Physical Page 3<br/>6 objects + 2 free"]
        end

        subgraph "Size Class 1024 bytes"
            Page5["Physical Page 4-5<br/>Spanning allocation<br/>4 objects"]
        end
    end
```

### 8.4.4 针对 Android 的 zRAM 调优

lmkd 对 zRAM 的行为了如指掌。若干 lmkd 属性直接影响到在做出查杀决策时如何考虑交换空间：

```c
// system/memory/lmkd/lmkd.cpp (get_free_swap, around line 2027)
// In the case of ZRAM, mi->field.free_swap can't be used directly
// because swap space is taken from free memory or reclaimed.
// Use the lowest of free_swap and easily available memory to
// measure free swap because they represent how much swap space
// the system will consider to use and how much it can actually use.
static inline int64_t get_free_swap(union meminfo *mi) {
    if (swap_compression_ratio)
        return std::min(mi->field.free_swap,
                        mi->field.easy_available * swap_compression_ratio /
                        swap_compression_ratio_div);
    return mi->field.free_swap;
}
```

这是一个关键的洞察：内核上报的空闲交换空间（`/proc/meminfo` 中的 `SwapFree`）在 zRAM 上可能具有误导性，因为交换空间本身会消耗物理 RAM。如果系统有 100 MB 空闲交换空间，但只有 50 MB 空闲物理 RAM，那么它实际上只能交换出 50 MB（压缩前）。`swap_compression_ratio` 属性（默认 1:1）会调整这一计算。

### 8.4.5 zRAM 回写

Android 10 及以上版本支持 zRAM 回写（writeback），即将冷的压缩页写入后备设备（通常是 `/data` 上文件的循环设备）。底层内核接口是 zRAM sysfs 节点集：

```
# Kernel sysfs interface (driven by mmd on Android 17)
write /sys/block/zram0/backing_dev /dev/block/loopX

# Trigger writeback of idle pages
write /sys/block/zram0/idle all
write /sys/block/zram0/writeback idle
```

回写通过将不常访问的页面移入闪存来降低 zRAM 的内存占用。出于对闪存磨损的担忧，这一操作较为谨慎。在 Android 17 上，这种全设备“空闲回写”不再是固定的 init 脚本：`mmd` 会根据策略属性（`mmd.zram.writeback.*`）决定*何时*以及*回写多少*，并且会根据内存利用率动态调整空闲页的年龄。内核通过 `CONFIG_ZRAM_TRACK_ENTRY_ACTIME` / `CONFIG_ZRAM_MEMORY_TRACKING` 暴露空闲跟踪；当两者都不存在时，`mmd` 会退化为基于定时器将所有页面标记为空闲（参见 `system/memory/mmd/src/zram/writeback.rs` 和 `system/memory/mmd/src/zram/idle.rs`）。A17 还在此全设备路径的基础上增加了*按进程*回写和预取，相关内容在第 8.10.3 节中介绍。第 8.10 节记录了完整的回写与再压缩策略调节参数。

### 8.4.6 监控 zRAM 性能

```shell
# Check zRAM status
adb shell cat /sys/block/zram0/mm_stat
# Output: orig_data_size compr_data_size mem_used_total mem_limit
#         max_used_total same_pages pages_compacted huge_pages

# Check swap usage
adb shell cat /proc/meminfo | grep -i swap
# SwapTotal:       2097148 kB
# SwapFree:        1234567 kB
# SwapCached:       123456 kB

# Check zRAM compression stats
adb shell cat /sys/block/zram0/stat
```

### 8.4.7 zRAM 与 lmkd 交互总结

以下图表总结了 zRAM 与 lmkd 查杀决策之间的关系：

```mermaid
flowchart TD
    subgraph "Memory Pressure Response"
        Pressure["Memory pressure<br/>detected via PSI"]

        subgraph "Kernel Response"
            kswapd["kswapd daemon<br/>background reclaim"]
            DirectRecl["Direct reclaim<br/>synchronous, blocking"]
            FileEvict["Evict file pages<br/>from page cache"]
            AnonSwap["Swap anonymous pages<br/>to zRAM"]
        end

        subgraph "zRAM Processing"
            Compress["LZ4 compress page<br/>(4KB -> ~1.5KB typical)"]
            Store["Store in zsmalloc<br/>allocated memory"]
            Decompress["Decompress on fault<br/>(page needed again)"]
        end

        subgraph "lmkd Response"
            CheckSwap{"Free swap<br/>sufficient?"}
            CheckThrash{"Thrashing<br/>detected?"}
            Kill["Kill least important<br/>process"]
        end
    end

    Pressure --> kswapd
    kswapd --> FileEvict
    kswapd --> AnonSwap
    Pressure --> DirectRecl
    DirectRecl --> FileEvict
    DirectRecl --> AnonSwap

    AnonSwap --> Compress --> Store
    Store -->|Page fault| Decompress

    Pressure --> CheckSwap
    CheckSwap -->|Low| CheckThrash
    CheckThrash -->|Yes| Kill
    CheckSwap -->|OK| Monitor[Continue monitoring]
    CheckThrash -->|No| Monitor

    style Kill fill:#cc2222,color:#fff
    style Monitor fill:#44cc44,color:#000
```

### 8.4.8 针对不同设备类型的 zRAM 调优

不同设备类型需要不同的 zRAM 配置：

| 设备类型 | RAM | 推荐的 zRAM 大小 | 压缩算法 | 备注 |
|---|---|---|---|---|
| 低内存（Go） | 1-2 GB | RAM 的 50% | LZ4 | 最大化交换，最小化 CPU 开销 |
| 中端 | 4-6 GB | RAM 的 50%–75% | LZ4 | 在交换容量与性能之间取得平衡 |
| 旗舰 | 8-12 GB | RAM 的 50% | LZ4 或 ZSTD | 可承受更高的压缩 CPU 开销 |
| 高端 | 16 GB 以上 | RAM 的 25%–50% | ZSTD | 所需交换较少，优化压缩比 |

`ro.lmk.swap_compression_ratio` 属性应设置为与每台设备上观察到的压缩比相匹配：

```shell
# Measure actual compression ratio
adb shell "mm_stat=$(cat /sys/block/zram0/mm_stat); \
  orig=$(echo $mm_stat | awk '{print $1}'); \
  compr=$(echo $mm_stat | awk '{print $2}'); \
  ratio=$(echo \"scale=1; $orig / $compr\" | bc); \
  echo \"Actual compression ratio: ${ratio}:1\""

# Set the property accordingly
adb shell setprop persist.device_config.lmkd_native.swap_compression_ratio 3
adb shell setprop persist.device_config.lmkd_native.swap_compression_ratio_div 1
```

---
## 8.5 ION / DMA-BUF（图形缓冲区分配）

图形缓冲区是 Android 设备上最大的内存消耗源之一。单个 1080p RGBA 缓冲区大约占用 8 MB。图形管线需要专门的分配机制，以提供 CPU 和各种硬件加速器（GPU、视频编码器/解码器、显示控制器、相机 ISP）均可访问的内存。

### 8.5.1 演进：从 ION 到 DMA-BUF 堆

Android 的图形缓冲区分配经历了几代演进：

```mermaid
timeline
    title Graphics Buffer Allocation Evolution
    section Android 4.0-10
        ION allocator : "/dev/ion" device node
                      : Heap-based allocation (system, CMA, carveout)
                      : Custom IOCTL interface
    section Android 11+
        DMA-BUF Heaps : "/dev/dma_heap/" device directory
                      : Upstream Linux kernel support
                      : Per-heap device nodes
    section Transition
        BufferAllocator : Unified C++ wrapper
                        : Transparent fallback to ION
                        : Defined in libdmabufheap
    section Android 17
        ION removed : libdmabufheap drops the ION path
                    : Allocation goes straight to /dev/dma_heap/
                    : ION methods kept only as no-op shims
```

**源代码目录**：

- `system/memory/libion/` -- 遗留的 ION 用户空间库（仍然存在，但 `BufferAllocator` 不再使用）
- `system/memory/libdmabufheap/` -- DMA-BUF 堆分配器（Android 17 中唯一的路径）
- `frameworks/native/libs/ui/` -- GraphicBuffer、Gralloc 接口

第 8.5.2 节描述了转换前 ION 的工作方式；第 8.5.9 节说明其在 Android 17 中的移除。

### 8.5.2 ION 分配器（遗留）

ION 通过 `/dev/ion` 设备提供基于堆的内存分配：

```c
// system/memory/libion/ion.c (lines 58-63, 95-111)
int ion_open() {
    int fd = open("/dev/ion", O_RDONLY | O_CLOEXEC);
    if (fd < 0) ALOGE("open /dev/ion failed: %s", strerror(errno));
    return fd;
}

int ion_alloc(int fd, size_t len, size_t align,
              unsigned int heap_mask, unsigned int flags,
              ion_user_handle_t* handle) {
    struct ion_allocation_data data = {
        .len = len,
        .align = align,
        .heap_id_mask = heap_mask,
        .flags = flags,
    };
    return ion_ioctl(fd, ION_IOC_ALLOC, &data);
}
```

ION 支持两种 ABI 版本——库会检测当前使用的是哪一种：

```c
// system/memory/libion/ion.c (lines 40-56)
enum ion_version { ION_VERSION_UNKNOWN, ION_VERSION_MODERN, ION_VERSION_LEGACY };

int ion_is_legacy(int fd) {
    int version = atomic_load_explicit(&g_ion_version, memory_order_acquire);
    if (version == ION_VERSION_UNKNOWN) {
        int err = ion_free(fd, (ion_user_handle_t)0);
        version = (err == -ENOTTY) ? ION_VERSION_MODERN : ION_VERSION_LEGACY;
        atomic_store_explicit(&g_ion_version, version, memory_order_release);
    }
    return version == ION_VERSION_LEGACY;
}
```

ION 堆类型：

| 堆类型 | 描述 | 用例 |
|---|---|---|
| `ION_HEAP_SYSTEM` | 来自伙伴分配器的页面 | 通用缓冲区 |
| `ION_HEAP_SYSTEM_CONTIG` | 物理连续的页面 | 需要连续 DMA 的硬件 |
| `ION_HEAP_CARVEOUT` | 预留的物理内存区域 | 安全视频、可信执行 |
| `ION_HEAP_DMA` (CMA) | 连续内存分配器 | 相机、显示 |

### 8.5.3 DMA-BUF 堆（现代）

DMA-BUF 堆是 Linux 上游对 ION 的替代。每个堆在 `/dev/dma_heap/` 下暴露自己的设备节点，在 Android 17 中，该根目录是库所知的唯一分配路径（见第 8.5.9 节）：

```c
// system/memory/libdmabufheap/BufferAllocator.cpp (line 36)
static constexpr char kDmaHeapRoot[] = "/dev/dma_heap/";
```

`BufferAllocator::Alloc` 打开指定名称的堆并从中分配。早期版本会先尝试 DMA-BUF 堆，失败时回退到 `/dev/ion`；当前的代码移除了该回退，如果堆不存在则直接失败：

```c
// system/memory/libdmabufheap/BufferAllocator.cpp (Alloc)
int BufferAllocator::Alloc(const std::string& heap_name, size_t len, unsigned int) {
    int dma_buf_heap_fd = OpenDmabufHeap(heap_name);
    if (dma_buf_heap_fd < 0) return -1;

    return DmabufAlloc(heap_name, len, dma_buf_heap_fd);
}
```

通过 DMA-BUF 堆的分配使用一个简单的 ioctl：

```c
// system/memory/libdmabufheap/BufferAllocator.cpp (lines 216-236)
int BufferAllocator::DmabufAlloc(const std::string& heap_name,
                                  size_t len, int fd) {
    struct dma_heap_allocation_data heap_data{
        .len = len,
        .fd_flags = O_RDWR | O_CLOEXEC,
    };

    auto ret = TEMP_FAILURE_RETRY(
        ioctl(fd, DMA_HEAP_IOCTL_ALLOC, &heap_data));
    if (ret < 0) {
        PLOG(ERROR) << "Unable to allocate from DMA-BUF heap: "
                    << heap_name;
        return ret;
    }

    return heap_data.fd;  // Returns a DMA-BUF file descriptor
}
```

### 8.5.4 Gralloc：图形内存分配器 HAL

Gralloc（图形分配，Graphics Allocation）HAL 位于 ION/DMA-BUF 之上，提供分配图形缓冲区的标准化接口。它经历了多个版本的演进：

```c
// frameworks/native/libs/ui/GraphicBufferMapper.cpp (lines 60-83)
GraphicBufferMapper::GraphicBufferMapper() {
    mMapper = std::make_unique<const Gralloc5Mapper>();
    if (mMapper->isLoaded()) {
        mMapperVersion = Version::GRALLOC_5;
        return;
    }
    mMapper = std::make_unique<const Gralloc4Mapper>();
    if (mMapper->isLoaded()) {
        mMapperVersion = Version::GRALLOC_4;
        return;
    }
    mMapper = std::make_unique<const Gralloc3Mapper>();
    if (mMapper->isLoaded()) {
        mMapperVersion = Version::GRALLOC_3;
        return;
    }
    mMapper = std::make_unique<const Gralloc2Mapper>();
    if (mMapper->isLoaded()) {
        mMapperVersion = Version::GRALLOC_2;
        return;
    }
    LOG_ALWAYS_FATAL("gralloc-mapper is missing");
}
```

`GraphicBufferAllocator` 选择匹配的分配器实现：

```c
// frameworks/native/libs/ui/GraphicBufferAllocator.cpp (lines 54-76)
GraphicBufferAllocator::GraphicBufferAllocator()
    : mMapper(GraphicBufferMapper::getInstance()) {
    switch (mMapper.getMapperVersion()) {
        case GraphicBufferMapper::GRALLOC_5:
            mAllocator = std::make_unique<const Gralloc5Allocator>(
                reinterpret_cast<const Gralloc5Mapper&>(
                    mMapper.getGrallocMapper()));
            break;
        case GraphicBufferMapper::GRALLOC_4:
            mAllocator = std::make_unique<const Gralloc4Allocator>(/*...*/);
            break;
        case GraphicBufferMapper::GRALLOC_3:
            mAllocator = std::make_unique<const Gralloc3Allocator>(/*...*/);
            break;
        case GraphicBufferMapper::GRALLOC_2:
            mAllocator = std::make_unique<const Gralloc2Allocator>(/*...*/);
            break;
    }
}
```

### 8.5.5 GraphicBuffer 生命周期

```mermaid
sequenceDiagram
    participant App as Application
    participant SF as SurfaceFlinger
    participant GBA as GraphicBuffer Allocator
    participant Gralloc as Gralloc HAL
    participant DMA as DMA-BUF Heap / ION

    App->>SF: dequeueBuffer()
    SF->>GBA: allocate(w, h, format, usage)
    GBA->>Gralloc: allocate()
    Gralloc->>DMA: ioctl(DMA_HEAP_IOCTL_ALLOC)
    DMA-->>Gralloc: DMA-BUF fd
    Gralloc-->>GBA: buffer_handle_t + stride
    GBA-->>SF: GraphicBuffer
    SF-->>App: buffer slot

    App->>App: lock() + render + unlock()
    App->>SF: queueBuffer()
    SF->>SF: Compose with GPU/HWC
    SF->>App: releaseBuffer()

    Note over GBA: Buffer tracked in sAllocList<br/>with alloc_rec_t metadata
```

分配器维护着一个用于调试的全局分配列表：

```c
// frameworks/native/libs/ui/GraphicBufferAllocator.cpp (lines 89-111)
void GraphicBufferAllocator::dump(std::string& result, bool less) const {
    Mutex::Autolock _l(sLock);
    KeyedVector<buffer_handle_t, alloc_rec_t>& list(sAllocList);
    uint64_t total = 0;
    result.append("GraphicBufferAllocator buffers:\n");
    StringAppendF(&result,
        "%18s | %12s | %18s | %s | %8s | %10s | %s\n",
        "Handle", "Size", "W (Stride) x H",
        "Layers", "Format", "Usage", "Requestor");
    for (size_t i = 0; i < count; i++) {
        const alloc_rec_t& rec(list.valueAt(i));
        // ... format and print each allocation
        total += rec.size;
    }
    StringAppendF(&result,
        "Total allocated by GraphicBufferAllocator (estimate): "
        "%.2f KB\n", static_cast<double>(total) / 1024.0);
}
```

该转储可通过 `adb shell dumpsys SurfaceFlinger` 获取，并显示所有未释放的图形缓冲区分配。

### 8.5.6 HardwareBuffer：NDK 接口

对于 NDK 开发者，`AHardwareBuffer` 提供了分配图形缓冲区的公共 API：

```c
// frameworks/native/libs/ui/include/ui/GraphicBuffer.h
class GraphicBuffer {
    AHB_CONVERSION static GraphicBuffer* fromAHardwareBuffer(AHardwareBuffer*);
    AHB_CONVERSION AHardwareBuffer* toAHardwareBuffer();
};
```

影响分配的关键使用标志：

| 标志 | 值 | 描述 |
|---|---|---|
| `AHARDWAREBUFFER_USAGE_CPU_READ` | 多种 | CPU 需要读取访问 |
| `AHARDWAREBUFFER_USAGE_CPU_WRITE` | 多种 | CPU 需要写入访问 |
| `AHARDWAREBUFFER_USAGE_GPU_SAMPLED_IMAGE` | | GPU 纹理采样 |
| `AHARDWAREBUFFER_USAGE_GPU_COLOR_OUTPUT` | | GPU 渲染目标 |
| `AHARDWAREBUFFER_USAGE_COMPOSER_OVERLAY` | | 硬件合成器覆盖层 |
| `AHARDWAREBUFFER_USAGE_VIDEO_ENCODE` | | 视频编码器输入 |
| `AHARDWAREBUFFER_USAGE_CAMERA_WRITE` | | 相机输出缓冲区 |
| `AHARDWAREBUFFER_USAGE_PROTECTED_CONTENT` | | DRM 保护内容 |

DMA-BUF 分配器可根据这些标志将分配请求路由到不同的堆：

```c
// system/memory/libdmabufheap/BufferAllocator.cpp (lines 288-312)
int BufferAllocator::AllocSystem(bool cpu_access_needed, size_t len,
                                  unsigned int heap_flags) {
    if (!cpu_access_needed) {
        // Try uncached heap first for non-CPU buffers
        static bool uncached_support = [this]() -> bool {
            auto heaps = this->GetDmabufHeapList();
            return (heaps.find(kDmabufSystemUncachedHeapName)
                    != heaps.end());
        }();

        if (uncached_support) {
            int fd = OpenDmabufHeap(kDmabufSystemUncachedHeapName);
            return DmabufAlloc(kDmabufSystemUncachedHeapName, len, fd);
        }
    }
    // Fall back to cached system heap
    return Alloc(kDmabufSystemHeapName, len, heap_flags);
}
```

### 8.5.7 DMA-BUF 同步与缓存一致性

当 CPU 和硬件加速器共享内存时，必须显式管理缓存一致性：

```c
// system/memory/libdmabufheap/BufferAllocator.cpp (lines 369-382)
int BufferAllocator::DoSync(unsigned int dmabuf_fd, bool start,
                            SyncType sync_type, /*...*/) {
    if (uses_legacy_ion_iface_) {
        return LegacyIonCpuSync(dmabuf_fd, /*...*/);
    }

    struct dma_buf_sync sync = {
        .flags = (start ? DMA_BUF_SYNC_START : DMA_BUF_SYNC_END) |
                 static_cast<uint64_t>(sync_type),
    };
    return TEMP_FAILURE_RETRY(
        ioctl(dmabuf_fd, DMA_BUF_IOCTL_SYNC, &sync));
}
```

同步协议：
1. **CPU 访问前**：`CpuSyncStart()` —— 使缓存失效，以便 CPU 看到硬件的写入内容。
2. **CPU 访问后**：`CpuSyncEnd()` —— 刷新缓存，以便硬件看到 CPU 的写入内容。

```mermaid
sequenceDiagram
    participant CPU
    participant Cache as CPU Cache
    participant RAM as Physical Memory
    participant GPU

    Note over GPU,RAM: GPU renders to buffer
    GPU->>RAM: Write pixel data

    CPU->>Cache: CpuSyncStart(READ)
    Note over Cache: Invalidate cache lines<br/>for this buffer

    CPU->>RAM: Read pixel data (cache miss)
    RAM-->>Cache: Load fresh data
    Cache-->>CPU: Return pixels

    CPU->>CPU: Process pixels
    CPU->>Cache: Write modified pixels

    CPU->>Cache: CpuSyncEnd(WRITE)
    Note over Cache: Flush dirty cache lines
    Cache->>RAM: Write back modified data

    Note over GPU,RAM: GPU can now read<br/>CPU's modifications
```

### 8.5.8 GPU 内存追踪

lmkd 通过 BPF 映射图追踪 GPU 内存使用情况：

```c
// system/memory/lmkd/lmkd.cpp (read_gpu_total_kb, from line 1966)
static int64_t read_gpu_total_kb() {
    static android::base::unique_fd fd(
        android::bpf::mapRetrieveRO(
            "/sys/fs/bpf/map_gpuMem_gpu_mem_total_map"));
    static constexpr uint64_t kBpfKeyGpuTotalUsage = 0;
    uint64_t value;

    if (!fd.ok()) return 0;

    return android::bpf::findMapEntry(fd, &kBpfKeyGpuTotalUsage, &value)
        ? 0
        : (int32_t)(value / 1024);
}
```

该 BPF 映射图由一个 GPU 内存追踪 BPF 程序维护，该程序挂钩到 GPU 驱动程序的分配和释放路径，提供 GPU 内存总量，而无需在 lmkd 中包含特定于厂商的代码。

此 BPF 映射图提供给 lmkd 的是*系统级*总量，但无法将图形内存归因到特定进程。进程的许多 GPU 和图形缓冲区内存位于驱动程序私有的分配中，这些分配永远不会出现在该进程的 `/proc/<pid>/smaps` 中，因此单纯的 PSS 总和对图形密集型应用会严重低估。这一缺口由 `libmemtrack`（`system/memory/libmemtrack/`）填补，它是 memtrack HAL 的一个轻量客户端：调用者通过 `memtrack_proc_get(pid)` 填充 `memtrack_proc` 句柄，并读回每个进程的图形、GL 和“其他”总计。在内部，该库并不直接与厂商 HAL 通信，而是绑定到 `memtrack.proxy` 服务（`MemtrackProxyService`，位于 `frameworks/native/services/memtrackproxy/`），该服务作为每设备 memtrack HAL 的前端。这就是生成第 8.7.1 节所示 `dumpsys meminfo` 输出中 `GL mtrack` 行的路径——从进程到 `libmemtrack` 到 memtrack 代理再到 HAL；JNI 层（`frameworks/base/core/jni/android_os_Debug.cpp`）调用 `memtrack_proc_get()` 将缺失的图形内存添加到每个进程的报告。

### 8.5.9 Android 17 中 ION 的移除

Android 17 移除了 ION 作为受支持的分配器。`libdmabufheap`（提交“libdmabufheap: Remove most ION support”）移除了所有的 ION 代码路径：`BufferAllocator` 不再打开 `/dev/ion`，`kIonDevice` 和 `kIonSystemHeapName` 常量已从 `BufferAllocator.cpp` 中移除，分配直接通过 `/dev/dma_heap/` 进行。为预构建组件保持 ABI 稳定，类似 ION 的入口点仅保留在头文件中；它们被标记为弃用，并无实际功能：

```cpp
// system/memory/libdmabufheap/BufferAllocator.cpp
[[deprecated("ION support is removed. Retained for binary compatibility.")]]
bool BufferAllocator::CheckIonSupport() {
    return false;
}

[[deprecated("ION support is removed. Retained for binary compatibility.")]]
int BufferAllocator::MapNameToIonHeap(const std::string&, const std::string&, unsigned int,
                                      unsigned int, unsigned int) {
    /* If ION support is not detected, ignore the mappings */
    return 0;
}
```

`CheckIonSupport()` 返回 `false`，`MapNameToIonHeap()` 为无操作，遗留的对齐和 `CustomCpuSyncLegacyIon` 重载转发到其仅 DMA-BUF 的等效实现。头文件（`system/memory/libdmabufheap/include/BufferAllocator/BufferAllocator.h`）将保留的 `ion_fd_` 字段和 `ion_heap_data`/`IonHeapConfig` 结构体标记为 `[[deprecated("Retained for ABI compatibility for GRF")]]`，因此它们占用对象空间，但从不被填充。

对厂商而言，这意味着设备必须附带 DMA-BUF 堆：每个过去作为 ION 堆使用的缓冲池都需要一个匹配的 `/dev/dma_heap/<name>` 节点，通过内核的 `dma-buf` 堆框架（系统堆、CMA 以及特定于厂商的堆）注册，而非旧的 ION 堆注册。`MapNameToIonHeap()` 过去所提供的堆名称到属性的映射现在保存在 `/vendor/etc/dma_heap.json`（随此变更添加的模式）中，由 `BufferAllocator` 的 Rust 和 C++ 配置读取器使用。`system/memory/libion/` 仍以独立库的形式存在，但 `BufferAllocator` 不再链接其分配路径，因此直接调用 `libion` 的厂商二进制程序是访问 `/dev/ion` 的唯一剩余方式，而这依赖于仍构建 ION 驱动程序的内核。Android 17 的参考配置未启用 `CONFIG_ION`；树中仅剩的 `CONFIG_ION=y` 行是旧的 `kernel/configs/s/`（Android 12）建议配置。
## 8.6 匿名共享内存与 Memfd

匿名共享内存（ashmem）和 memfd 是用于创建共享内存区域的机制，可跨进程传递，通常通过 Binder 实现。

### 8.6.1 Ashmem（Android 共享内存）

Ashmem 是 Android 最初的共享内存机制，以内核驱动程序形式实现，位于 `drivers/staging/android/ashmem.c`。它提供：

- **命名区域**：每个区域都有一个名称，可在 `/proc/[pid]/maps` 中查看以协助调试。
- **钉住/解除钉住**：区域可解除钉住，允许内核在内存压力下回收其内存，并在需要时重新钉住。
- **基于尺寸的分配**：与 POSIX 共享内存不同，ashmem 区域大小可调整。

典型使用模式：

```c
// Traditional ashmem usage (deprecated in favor of memfd)
#include <linux/ashmem.h>

int fd = open("/dev/ashmem", O_RDWR);
ioctl(fd, ASHMEM_SET_NAME, "my-shared-region");
ioctl(fd, ASHMEM_SET_SIZE, 4096);
void* ptr = mmap(NULL, 4096, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);

// Pin/unpin for memory pressure response
struct ashmem_pin pin = { .offset = 0, .len = 0 };  // entire region
ioctl(fd, ASHMEM_UNPIN, &pin);   // Allow kernel to reclaim
ioctl(fd, ASHMEM_PIN, &pin);     // Re-pin before access
// Returns ASHMEM_WAS_PURGED if data was reclaimed
```

### 8.6.2 Memfd：现代替代方案

Android 正在从 ashmem 过渡到 `memfd_create()`，这是一个标准 Linux 系统调用，用于创建由 tmpfs 文件系统支持的匿名文件描述符。Memfd 具有以下优势：

- **上游内核支持**：无需 Android 特定的内核补丁。
- **密封**：`fcntl(fd, F_ADD_SEALS, ...)` 可将区域设为只读或防止调整大小。
- **更好的安全性**：基于文件描述符的共享天生就能与 seccomp 和 SELinux 良好配合。

```c
// Modern shared memory creation
#include <sys/mman.h>

int fd = memfd_create("my-shared-region", MFD_CLOEXEC | MFD_ALLOW_SEALING);
ftruncate(fd, 4096);
void* ptr = mmap(NULL, 4096, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);

// Seal to prevent modification after initialization
fcntl(fd, F_ADD_SEALS, F_SEAL_SHRINK | F_SEAL_GROW | F_SEAL_WRITE);
```

### 8.6.3 Binder 中的共享内存

对于传递大数据，共享内存对 Binder IPC 至关重要。典型模式如下：

```mermaid
sequenceDiagram
    participant A as Process A
    participant Binder as Binder Driver
    participant B as Process B

    A->>A: memfd_create("data")
    A->>A: mmap() + write data
    A->>Binder: Send fd via Binder transaction<br/>(BINDER_TYPE_FD)
    Binder->>B: Deliver fd (new fd number)
    B->>B: mmap(received_fd)
    B->>B: Read shared data

    Note over A,B: Both processes now have<br/>read access to same<br/>physical pages
```

### 8.6.4 SharedMemory Java API

`android.os.SharedMemory` 类为 Java 代码封装了 memfd：

```java
// Create shared memory
SharedMemory shm = SharedMemory.create("my-region", 4096);
ByteBuffer buffer = shm.mapReadWrite();
buffer.putInt(42);
shm.setProtect(OsConstants.PROT_READ); // Make read-only

// Pass to another process via Binder (implements Parcelable)
parcel.writeParcelable(shm, 0);
```

### 8.6.5 可清除内存

memfd 无法直接替代的 ashmem 特性之一是「可清除内存（Purgeable Memory）」——即解除钉住内存区域，让内核在压力下回收它们。这种模式对缓存非常重要：

```mermaid
graph TD
    subgraph "Ashmem Purgeable Memory"
        Pinned["PINNED state<br/>Memory in use<br/>Data guaranteed valid"]
        Unpinned["UNPINNED state<br/>Memory reclaimable<br/>Data may be purged"]
        Purged["PURGED state<br/>Memory reclaimed by kernel<br/>Data lost"]
    end

    Pinned -->|"ASHMEM_UNPIN"| Unpinned
    Unpinned -->|"ASHMEM_PIN<br/>(success)"| Pinned
    Unpinned -->|"Kernel reclaim<br/>(memory pressure)"| Purged
    Purged -->|"ASHMEM_PIN<br/>(returns WAS_PURGED)"| Pinned
```

对于基于 memfd 的替代方案，Android 通过 NDK 提供 `ASharedMemory_setProt()`，并且框架通过显式缓存管理而非内核辅助的解除钉住来处理可清除性。

### 8.6.6 共享区域的内存计账

共享内存带来了记账方面的挑战：

- **PSS（Proportional Set Size，按比例内存占用）**：共享页面在所有映射它的进程之间平均分摊。一个 4 KB 页面若被 4 个进程映射，则每个进程的 PSS 增加 1 KB。
- **RSS（Resident Set Size，常驻内存占用）**：每个进程在其 RSS 中都计算完整页面。
- **USS（Unique Set Size，独占内存占用）**：仅包含由该进程独占映射的页面。

`dumpsys meminfo` 的输出展示了每个进程的这些差异。

### 8.6.7 Ashmem 与 Memfd 的比较

| 特性 | Ashmem | Memfd |
|---|---|---|
| **内核支持** | Android 专用驱动 | 上游 Linux 系统调用 |
| **创建** | `open("/dev/ashmem")` + ioctl | `memfd_create()` |
| **命名** | `ASHMEM_SET_NAME` ioctl | `memfd_create()` 参数中的名称 |
| **调整大小** | `ASHMEM_SET_SIZE` ioctl | `ftruncate()` |
| **密封** | 不支持 | 通过 `fcntl()` 的 `F_SEAL_*` |
| **可清除** | `ASHMEM_PIN`/`ASHMEM_UNPIN` | 不直接支持 |
| **SELinux** | 自定义策略规则 | 标准文件描述符策略 |
| **seccomp** | 需要 ioctl 允许列表 | 标准系统调用过滤 |
| **可用性** | 所有 Android 版本 | Android 10+ (API 29+) |
| **NDK API** | `ASharedMemory_create()` | `ASharedMemory_create()` (内部使用 memfd) |
| **Binder 传输** | 通过 `BINDER_TYPE_FD` | 通过 `BINDER_TYPE_FD` |

### 8.6.8 内存映射模式

mmap 标志的选择会显著影响内存行为：

```mermaid
graph TD
    subgraph "mmap Flag Combinations"
        subgraph "MAP_PRIVATE + MAP_ANONYMOUS"
            PA["Private anonymous<br/>- Heap memory (malloc)<br/>- Thread stacks<br/>- CoW on fork"]
        end

        subgraph "MAP_SHARED + MAP_ANONYMOUS"
            SA["Shared anonymous<br/>- ashmem/memfd regions<br/>- Binder shared memory<br/>- Visible in both processes"]
        end

        subgraph "MAP_PRIVATE + file-backed"
            PF["Private file mapping<br/>- .so text/data sections<br/>- DEX/OAT files<br/>- CoW: modifications are private"]
        end

        subgraph "MAP_SHARED + file-backed"
            SF["Shared file mapping<br/>- File I/O (mmap'd files)<br/>- Writes visible to all mappers<br/>- Changes persist to disk"]
        end
    end

    PA -->|"Swap to zRAM"| zRAM["zRAM<br/>(compressed swap)"]
    SA -->|"Swap to zRAM"| zRAM
    PF -->|"Evict (re-read from file)"| PageCache["Page cache"]
    SF -->|"Write back to file"| Disk["Disk/Flash"]
```

---
## 8.7 内存分析

Android 提供了一整套工具，用于在不同细节层级上分析内存使用情况，从高层次的应用级摘要到单个分配的调用回溯。

### 8.7.1 dumpsys meminfo

用于快速进行内存分析的主要工具：

```shell
# System-wide memory summary
adb shell dumpsys meminfo

# Per-process detailed breakdown
adb shell dumpsys meminfo <package-name-or-pid>
```

示例输出结构：

```
Applications Memory Usage (in Kilobytes):
Uptime: 12345678 Realtime: 12345678

** MEMINFO in pid 1234 [com.example.app] **
                   Pss  Private  Private  SwapPss   Rss
                 Total    Dirty    Clean    Dirty  Total
                ------   ------   ------   ------  ------
  Native Heap    12345    12300       45      234   15678
  Dalvik Heap     8765     8700       65      123   12345
  Dalvik Other    1234     1200       34        0    2345
        Stack      234      234        0        0     512
       Ashmem       56       56        0        0     100
    Other dev        8        0        8        0      16
     .so mmap     3456      100     2000        0    8000
    .jar mmap        0        0        0        0       0
    .apk mmap     1234        0     1234        0    5000
    .ttf mmap      234        0      234        0     500
    .dex mmap     2345       56     2289        0    3456
    .oat mmap      567        0      567        0    1234
    .art mmap     1234      800      434        0    3456
   Other mmap      456      100      356        0    1000
    GL mtrack    15000    15000        0        0   15000
      Unknown     2345     2300       45        0    4567
        TOTAL    50069    41046     7311      357   73189
```

关键列：

- **Pss Total**：比例集大小（Proportional Set Size）—— 衡量进程内存影响的最准确指标。
- **Private Dirty**：由此进程修改且无法共享的页面。
- **Private Clean**：未修改的私有页面（例如从 APK 加载的代码）。
- **SwapPss Dirty**：比例化的交换空间用量。
- **Rss Total**：映射的总页面数（包括以全额计数的共享页面）。

### 8.7.2 procstats

`procstats` 服务会跟踪每个进程随时间变化的内存使用情况，这对于识别长期趋势和后台内存泄漏非常有用：

```shell
# Current process stats
adb shell dumpsys procstats

# Last 3 hours
adb shell dumpsys procstats --hours 3

# CSV output for analysis
adb shell dumpsys procstats --csv
```

procstats 将进程归类为不同状态（前台、后台、已缓存等），并跟踪每个状态下的 PSS。输出结果包括每个进程在不同状态下的最小/平均/最大 PSS，从而能够识别出内存使用逐渐增长的进程。

### 8.7.3 heapprofd（Perfetto 原生堆分析）

`heapprofd` 是一个无守护进程的堆分析器，能够以极低的开销捕获分配回溯。它与 Perfetto 集成以进行跟踪数据收集：

```shell
# Profile a running process
adb shell perfetto \
  -c - --txt \
  -o /data/misc/perfetto-traces/heap.perfetto-trace <<EOF
buffers: {
    size_kb: 65536
    fill_policy: RING_BUFFER
}
data_sources: {
    config {
        name: "android.heapprofd"
        target_buffer: 0
        heapprofd_config {
            sampling_interval_bytes: 4096
            process_cmdline: "com.example.app"
            continuous_dump_config {
                dump_phase_ms: 0
                dump_interval_ms: 10000
            }
        }
    }
}
duration_ms: 30000
EOF
```

heapprofd 的工作原理如下：

1. **拦截 malloc/free**：使用一个预加载到目标进程中的共享库。
2. **采样**：并非记录每一次分配，而是仅记录每 N 个字节（可配置）中的一次。
3. **栈回溯**：在分配点捕获完整的调用栈。
4. **流式传输至 Perfetto**：结果被写入 Perfetto 跟踪基础设施。

输出结果可以在 [Perfetto UI](https://ui.perfetto.dev/) 中进行可视化，以火焰图展示分配热点。

### 8.7.4 showmap

`showmap` 基于 `/proc/[pid]/smaps` 提供进程内存映射的详细视图：

**源代码**：`system/memory/libmeminfo/tools/showmap.cpp`

```shell
# Show all mappings
adb shell showmap <pid>

# Output format
#  virtual                          shared   shared  private  private
#     size      RSS      PSS    clean    dirty    clean    dirty  # object
# -------- -------- -------- -------- -------- -------- -------- ----
#    12288     4096     1024     2048     1024      512      512  [anon:libc_malloc]
```

`system/memory/libmeminfo/tools/` 中的相关工具：

| 工具 | 用途 |
|---|---|
| `showmap.cpp` | 逐映射内存分解 |
| `procmem.cpp` | 进程内存摘要 |
| `procrank.cpp` | 按内存使用量对进程排序 |
| `librank.cpp` | 按内存消耗量对共享库排序 |
| `wsstop.cpp` | 工作集大小跟踪 |

### 8.7.5 libmemunreachable: 原生泄漏检测

`libmemunreachable` 是一个用于原生（C/C++）代码的运行时泄漏检测器。它通过对进程堆执行一次保守式垃圾回收扫描来工作。

**源代码**：`system/memory/libmemunreachable/`

检测算法（`system/memory/libmemunreachable/MemUnreachable.cpp`）：

```c++
// system/memory/libmemunreachable/MemUnreachable.cpp (lines 53-75)
class MemUnreachable {
public:
    MemUnreachable(pid_t pid, Allocator<void> allocator)
        : pid_(pid), allocator_(allocator), heap_walker_(allocator_) {}

    bool CollectAllocations(
        const allocator::vector<ThreadInfo>& threads,
        const allocator::vector<Mapping>& mappings,
        const allocator::vector<uintptr_t>& refs);

    bool GetUnreachableMemory(
        allocator::vector<Leak>& leaks, size_t limit,
        size_t* num_leaks, size_t* leak_bytes);
};
```

检测过程：

```mermaid
flowchart TD
    A[GetUnreachableMemory called] --> B[Create PtracerThread]
    B --> C["Ptrace all threads<br/>in target process"]
    C --> D["Capture thread registers<br/>and stack contents"]
    D --> E[Snapshot /proc/pid/maps]
    E --> F[Get Binder references]
    F --> G[Fork heap walker process]

    subgraph "Heap Walker (child process)"
        G --> H["Enumerate all heap allocations<br/>via malloc_iterate"]
        H --> I["Mark roots:<br/>- Global variables<br/>- Thread stacks<br/>- Thread registers<br/>- Binder references"]
        I --> J["Walk heap: for each root,<br/>scan for pointers to allocations"]
        J --> K["Unreachable = allocations<br/>not reachable from any root"]
        K --> L["Fold similar leaks<br/>by backtrace"]
        L --> M[Send results via pipe]
    end

    M --> N[Receive leak report]
```

代码会识别不同的映射类型，以便准确识别根引用：

```c++
// system/memory/libmemunreachable/MemUnreachable.cpp (lines 256-277)
// Heap mappings (potential leaks)
if (mapping_name == "[anon:libc_malloc]" ||
    StartsWith(mapping_name, "[anon:scudo:") ||
    StartsWith(mapping_name, "[anon:GWP-ASan")) {
    heap_mappings.emplace_back(*it);
}
// Dalvik heap (global roots)
else if (has_prefix(mapping_name, "[anon:dalvik-")) {
    globals_mappings.emplace_back(*it);
}
// Thread stacks
else if (has_prefix(mapping_name, "[stack")) {
    stack_mappings.emplace_back(*it);
}
```

命令行用法：

```shell
# Dump unreachable memory for a process
adb shell dumpsys -t 600 meminfo --unreachable <pid>

# Programmatic usage in native code
#include <memunreachable/memunreachable.h>
android::UnreachableMemoryInfo info;
android::GetUnreachableMemory(info, 100);
ALOGE("%s", info.ToString(true).c_str());
```

### 8.7.6 内存分析决策树

选择正确的工具取决于你正在调查的问题：

```mermaid
flowchart TD
    Start["Memory Issue<br/>Detected"] --> Q1{"What kind<br/>of issue?"}

    Q1 -->|"High overall<br/>memory usage"| DumpSys["dumpsys meminfo<br/>(system-wide overview)"]
    Q1 -->|"Single app<br/>using too much"| AppDebug["dumpsys meminfo {pkg}<br/>(per-app breakdown)"]
    Q1 -->|"Gradual memory<br/>increase over time"| ProcStats["procstats<br/>(long-term trends)"]
    Q1 -->|"Native memory<br/>leak"| NativeLeak["heapprofd via Perfetto<br/>(allocation backtraces)"]
    Q1 -->|"Java/Kotlin<br/>memory leak"| JavaLeak["Android Studio Profiler<br/>or hprof dump"]
    Q1 -->|"Unreachable native<br/>allocations"| Unreachable["libmemunreachable<br/>(conservative GC scan)"]
    Q1 -->|"Graphics buffer<br/>leak"| GraphicsLeak["dumpsys SurfaceFlinger<br/>+ dumpsys gpu"]
    Q1 -->|"Per-mapping<br/>breakdown"| ShowMap["showmap {pid}<br/>(smaps analysis)"]
    Q1 -->|"Real-time system<br/>monitoring"| Perfetto["Perfetto trace<br/>(sys_stats + process_stats)"]
    Q1 -->|"Shared library<br/>memory impact"| LibRank["librank<br/>(library memory ranking)"]

    DumpSys --> Narrow["Identify problematic<br/>process"]
    Narrow --> AppDebug
    AppDebug --> Q2{"Native or<br/>managed heap?"}
    Q2 -->|Native| NativeLeak
    Q2 -->|Managed| JavaLeak

    style NativeLeak fill:#4488cc,color:#fff
    style JavaLeak fill:#4488cc,color:#fff
    style Unreachable fill:#4488cc,color:#fff
```

### 8.7.7 理解内存指标

各种内存指标可能令人困惑。以下是每个指标的准确定义：

```mermaid
graph TD
    subgraph "Memory Metric Relationships"
        VSS["VSS (Virtual Set Size)<br/>Total virtual address space<br/>= All mapped regions<br/>Includes unmapped reservations"]

        RSS["RSS (Resident Set Size)<br/>Pages physically in RAM<br/>Includes shared pages<br/>at full count"]

        PSS["PSS (Proportional Set Size)<br/>Private pages at full count<br/>+ Shared pages divided<br/>among mapping processes"]

        USS["USS (Unique Set Size)<br/>Only private pages<br/>= Private Clean + Private Dirty"]

        SwapPSS["SwapPSS<br/>Proportional swap usage<br/>Same as PSS but for<br/>swapped-out pages"]
    end

    VSS -->|"Minus unmapped<br/>+ demand-paged"| RSS
    RSS -->|"Shared pages<br/>proportionally counted"| PSS
    PSS -->|"Minus shared<br/>pages entirely"| USS

    style PSS fill:#44cc44,color:#000
```

**PSS 是推荐用于比较进程间内存使用的指标**，因为它能恰当地计算共享内存，而不会重复计算。

| 指标 | 最适合 | 局限性 |
|---|---|---|
| **VSS** | 检测地址空间耗尽 | 严重高估实际内存使用 |
| **RSS** | 瞬时物理内存使用 | 重复计算共享页面 |
| **PSS** | 进程间的公平比较 | 计算速度慢（需要 smaps） |
| **USS** | 理解私有内存成本 | 完全忽略共享内存 |
| **SwapPSS** | 理解总体内存影响 | 仅在较新的内核上可用 |

### 8.7.8 阅读 dumpsys meminfo 输出

详细解释如何解读单个进程的 `dumpsys meminfo` 输出：

```
** MEMINFO in pid 1234 [com.example.app] **
                   Pss  Private  Private  SwapPss   Rss
                 Total    Dirty    Clean    Dirty  Total
                ------   ------   ------   ------  ------
  Native Heap    12345    12300       45      234   15678
```

- **Native Heap**：通过 `malloc()`、`new` 等在原生代码中分配的内存。
  - `Private Dirty`：已修改的堆页面（原生分配的“真实成本”）。
  - `Private Clean`：在堆中很少见，可能表示已复制但尚未修改的写时复制页面。
  - `SwapPss Dirty`：已被交换到 zRAM 的堆页面。

```
  Dalvik Heap     8765     8700       65      123   12345
```

- **Dalvik Heap**：ART 用于 Java/Kotlin 对象的托管堆。
  - 较高的 `Private Dirty` 表明存在许多活跃对象。
  - `SwapPss` 显示了 ART 的 GC 未回收但被内核换出的对象。

```
  .so mmap     3456      100     2000        0    8000
```

- **.so mmap**：共享库映射。
  - `Private Clean` (2000)：加载到该进程私有地址空间中的库代码页面。
  - `Private Dirty` (100)：已修改的库数据（全局变量、可写数据段）。
  - 高 RSS 但低 PSS 表明与其他进程的共享良好。

```
  .dex mmap     2345       56     2289        0    3456
```

- **.dex mmap**：DEX 文件映射（应用代码）。
  - 主要是 `Private Clean`：从 APK 加载的代码页面。
  - 这些页面由 APK 文件支持，可以被回收而无需交换。

```
        TOTAL    50069    41046     7311      357   73189
```

- **TOTAL**：所有类别的总和。
  - **关键洞察**：`Private Dirty` (41046) 是该进程无法减少的内存占用。
  - `Private Clean` (7311) 可以通过回收并从后备文件重新读出来回收。
  - `SwapPss` (357) 表示在 zRAM 中额外消耗的内存。

### 8.7.9 Perfetto 内存计数器

Perfetto 通过其 `linux.process_stats` 和 `linux.sys_stats` 数据源提供系统范围内的内存跟踪：

```shell
# Collect memory counters with Perfetto
adb shell perfetto \
  -c - --txt \
  -o /data/misc/perfetto-traces/mem.perfetto-trace <<EOF
buffers: { size_kb: 32768 }
data_sources: {
    config {
        name: "linux.process_stats"
        target_buffer: 0
        process_stats_config {
            scan_all_processes_on_start: true
            proc_stats_poll_ms: 1000
        }
    }
}
data_sources: {
    config {
        name: "linux.sys_stats"
        target_buffer: 0
        sys_stats_config {
            meminfo_period_ms: 1000
            meminfo_counters: MEMINFO_MEM_FREE
            meminfo_counters: MEMINFO_CACHED
            meminfo_counters: MEMINFO_SWAP_FREE
            vmstat_period_ms: 1000
            vmstat_counters: VMSTAT_PGSCAN_KSWAPD
            vmstat_counters: VMSTAT_PGSCAN_DIRECT
        }
    }
}
duration_ms: 60000
EOF
```

### 8.7.10 /proc 文件系统中的内存相关文件

`/proc` 文件系统暴露了每个进程和系统范围内的内存信息：

| 路径 | 内容 |
|---|---|
| `/proc/meminfo` | 系统范围内存统计 |
| `/proc/[pid]/status` | 进程状态，包括 VmRSS、VmSwap |
| `/proc/[pid]/statm` | 以页为单位的进程内存（总计、常驻、共享、文本、数据） |
| `/proc/[pid]/maps` | 虚拟内存映射 |
| `/proc/[pid]/smaps` | 详细的逐映射统计 |
| `/proc/[pid]/smaps_rollup` | 聚合的 smaps 数据（更快） |
| `/proc/[pid]/oom_score_adj` | OOM 调整分数 |
| `/proc/[pid]/oom_score` | 内核计算的 OOM 分数 |
| `/proc/vmstat` | 虚拟内存统计 |
| `/proc/zoneinfo` | 每个内存区的信息 |
| `/proc/pressure/memory` | PSI 内存压力 |
| `/proc/pressure/io` | PSI I/O 压力 |
| `/proc/pressure/cpu` | PSI CPU 压力 |

### 8.7.11 libprocinfo：权威的 /proc 解析器

几乎前面几节提到的所有工具——`showmap`、`procrank`、`dumpsys meminfo` 的 JNI 路径、heapprofd 的回溯器——都需要读取相同的几个 `/proc/<pid>` 文件，并将其文本转换为结构化记录。Android 并没有让每个工具都重新实现一个脆弱的行解析器，而是将这项工作集中到了一个小的、以头文件为主的库 `libprocinfo`（`system/libprocinfo/`）中。它是本章不断引用的 `/proc/<pid>/{status,task,maps}` 文件的权威解析器，树中数十个模块都依赖它——包括 `libmeminfo`、`libunwindstack`、`simpleperf`、`debuggerd` 和 `init`。

该库在 `android::procinfo` 命名空间下提供了两个头文件：

| 头文件 | 解析内容 | 关键 API |
|---|---|---|
| `system/libprocinfo/include/procinfo/process.h` | `/proc/<tid>/status` 和 `task/` 目录 | `GetProcessInfo()`、`GetProcessInfoFromProcPidFd()`、`GetProcessTids()` |
| `system/libprocinfo/include/procinfo/process_map.h` | `/proc/<pid>/maps` | `ReadProcessMaps()`、`ReadMapFile()`、`ReadMapFileAsyncSafe()`、`MappedFileSize()` |

`GetProcessInfo()` 从单次读取 `status` 中填充一个 `struct ProcessInfo`（名称、状态、pid/tid/ppid、uid/gid 以及相对于启动时间的 `starttime`）；`...FromProcPidFd` 变体接受一个已经打开的 `/proc/<pid>` 目录 fd，这样持有进程的调用者（通过 pidfd 或 `openat` 固定进程）可以避免 pid 相关的 TOCTOU 窗口。`GetProcessTids()` 则通过列出进程的 `task/` 子目录来枚举其线程。

映射读取器是更有趣的另一半。`ParseMapsFileLine()` 将单行 `maps` 解码为起始/结束地址、保护标志、页偏移量、inode 以及后备对象的名称，而 `ReadProcessMaps()` 则驱动它对整个文件进行操作，为每个映射调用一次回调。有两个细节对本章其余部分很重要：

- **`ReadMapFileAsyncSafe()`** 将 `maps` 解析到调用者提供的固定缓冲区中，无需堆分配，因此可以在信号处理函数或其他可能持有或损坏堆的上下文中安全调用。它是为在分配器锁定的情况下进行进程内自 `maps` 迭代而设计的——即在 `malloc_disable()` / `ReadMapFileAsyncSafe()` / `malloc_enable()` 模式下，通过*分配*路径读取 `maps` 可能会导致死锁或快照偏差。实际上它没有生产环境调用者；其唯一的树内调用点是 bionic 的 malloc-iterate 测试（`bionic/tests/malloc_iterate_test.cpp`，恰好以这种方式包围调用）及 libprocinfo 自身的 `process_map_test.cpp`。崩溃工具的实现形式不同：`debuggerd` 及其 `crash_dump` 助手（第 58 章）是一个*独立*的进程，通过 `PTRACE_SEIZE` 附加到目标并从外部读取其 `maps`，而 `libunwindstack`（`system/unwinding/libunwindstack/Maps.cpp`）则是通过*分配*路径 `ReadMapFile()` / `ReadMapFileContent()` 读取。两者仍基于 `libprocinfo`，只是不使用异步安全变体。
- **`MappedFileSize()`** 返回映射实际由文件支持的部分的大小。正如头文件所指出的，在页面大小大于 4 KB 的构建中，以往认为文件映射完全由文件支持的假设越来越不成立，因此计量工具必须将大小限制在实际文件大小范围内，以避免计算（或尝试获取）文件末尾之后字节的占用。第 8.11 节介绍了导致这种情况的页面大小过渡。

`MapInfo` 还规范化了内核为 MTE-globals 映射生成的 `[anon:mt:...]` 名称（第 8.9.2 节），重新提取原始的页偏移量和基名，以便下游工具报告真正的段而非匿名块。由于 `libmeminfo` 的 smaps 读取器构建在这些原语之上，因此 `dumpsys meminfo` 和 `showmap` 中的每个 PSS/RSS 数值最终都会通过 `libprocinfo` 流动。
## 8.8 应用内存管理

### 8.8.1 ActivityManager 内存裁剪

Android 框架通过 `ActivityManagerService` (AMS) 积极管理应用内存。当系统检测到内存压力时，AMS 会向应用发送 `onTrimMemory()` 回调，让应用有机会在系统被迫终止进程前释放缓存资源。

裁剪级别定义在 `ComponentCallbacks2.java` 中：

```java
// frameworks/base/core/java/android/content/ComponentCallbacks2.java

// Running process levels (app is in foreground or near-foreground)
static final int TRIM_MEMORY_RUNNING_MODERATE = 5;   // Moderate pressure
static final int TRIM_MEMORY_RUNNING_LOW = 10;        // Low memory available
static final int TRIM_MEMORY_RUNNING_CRITICAL = 15;   // Critical, kills imminent

// Background process levels
static final int TRIM_MEMORY_UI_HIDDEN = 20;          // UI no longer visible
static final int TRIM_MEMORY_BACKGROUND = 40;          // In background LRU list
static final int TRIM_MEMORY_MODERATE = 60;            // Middle of LRU list
static final int TRIM_MEMORY_COMPLETE = 80;            // Bottom of LRU list
```

```mermaid
graph TD
    subgraph "Memory Trim Levels"
        direction TB
        A["TRIM_MEMORY_RUNNING_MODERATE (5)<br/>System is under moderate pressure"]
        B["TRIM_MEMORY_RUNNING_LOW (10)<br/>System is running low"]
        C["TRIM_MEMORY_RUNNING_CRITICAL (15)<br/>System about to kill processes"]
        D["TRIM_MEMORY_UI_HIDDEN (20)<br/>App UI no longer visible"]
        E["TRIM_MEMORY_BACKGROUND (40)<br/>App is in background list"]
        F["TRIM_MEMORY_MODERATE (60)<br/>App in middle of list"]
        G["TRIM_MEMORY_COMPLETE (80)<br/>App near end of list<br/>Kill imminent"]
    end

    A -->|"Increasing<br/>pressure"| B -->|"Increasing<br/>pressure"| C
    D -->|"App moves<br/>down LRU"| E -->|"App moves<br/>down LRU"| F -->|"App moves<br/>down LRU"| G

    style A fill:#88cc88
    style B fill:#cccc44
    style C fill:#cc8844
    style D fill:#cccccc
    style E fill:#cc8844
    style F fill:#cc4444
    style G fill:#aa2222,color:#fff
```

### 8.8.2 AppProfiler

`AppProfiler` 类（`frameworks/base/services/core/java/com/android/server/am/AppProfiler.java`）负责管理内存状态跟踪和裁剪回调：

```java
// frameworks/base/services/core/java/com/android/server/am/AppProfiler.java

public class AppProfiler {
    // Called periodically to update low memory state
    void updateLowMemStateLSP(int numCached, int numEmpty,
                               int numTrimming, long now) {
        // Determine current memory state
        // Send TRIM_MEMORY callbacks to appropriate processes
    }

    // Trim UI-hidden processes
    private void trimMemoryUiHiddenIfNecessaryLSP(ProcessRecord app) {
        // Send TRIM_MEMORY_UI_HIDDEN when app loses visibility
    }
}
```

### 8.8.3 ProcessList 与 OOM 调整

`ProcessList` 类管理进程重要性到 OOM 分数的映射：

```java
// frameworks/base/services/core/java/com/android/server/am/ProcessList.java

public final class ProcessList {
    // OOM adjustment levels (lines 213-284)
    public static final int CACHED_APP_MIN_ADJ = 900;
    public static final int PERCEPTIBLE_APP_ADJ = 200;
    public static final int VISIBLE_APP_ADJ = 100;
    public static final int FOREGROUND_APP_ADJ = 0;

    // Default minfree levels for lmkd
    private static final int[] mOomAdj = new int[] {
        FOREGROUND_APP_ADJ, VISIBLE_APP_ADJ, PERCEPTIBLE_APP_ADJ,
        PERCEPTIBLE_LOW_APP_ADJ, CACHED_APP_MIN_ADJ,
        CACHED_APP_LMK_FIRST_ADJ
    };

    // Set the oom_adj for a process
    public static void setOomAdj(int pid, int uid, int amt) {
        // Writes to /proc/[pid]/oom_score_adj via lmkd socket
    }
}
```

### 8.8.4 AMS 如何与 lmkd 通信

进程优先级变化时的通信流程：

```mermaid
sequenceDiagram
    participant App as Activity Lifecycle
    participant AMS as Activity Manager
    participant OomAdj as OomAdjuster
    participant ProcList as ProcessList
    participant LMKD as lmkd

    App->>AMS: Activity paused/stopped
    AMS->>OomAdj: updateOomAdjLocked()
    OomAdj->>OomAdj: Compute new oom_adj<br/>based on activity state
    OomAdj->>ProcList: setOomAdj(pid, uid, newAdj)
    ProcList->>LMKD: LMK_PROCPRIO packet<br/>(via Unix socket)
    LMKD->>LMKD: Update proc in adjslot_list
    LMKD->>LMKD: Write to /proc/pid/oom_score_adj
    LMKD->>LMKD: Set cgroup soft limit

    Note over App,LMKD: Process priority now reflects<br/>its current importance
```

### 8.8.5 内存限制与阈值

Android 对应用施加了若干内存限制：

```mermaid
graph TD
    subgraph "Per-App Memory Limits"
        DalvikLimit["dalvik.vm.heapsize<br/>(max Dalvik heap, e.g., 512 MB)"]
        GrowthLimit["dalvik.vm.heapgrowthlimit<br/>(default heap limit, e.g., 256 MB)"]
        LargeHeap["android:largeHeap=true<br/>(allows up to heapsize)"]
        NativeLimit["No hard limit<br/>(bounded by system RAM<br/>and lmkd kills)"]
    end

    GrowthLimit -->|"App requests<br/>largeHeap"| LargeHeap
    LargeHeap --> DalvikLimit

    subgraph "System-wide Thresholds"
        CachedThresh["Cached app threshold<br/>(typically ~250 MB free)"]
        VisibleThresh["Visible app threshold<br/>(typically ~100 MB free)"]
        ForegroundThresh["Foreground app threshold<br/>(typically ~75 MB free)"]
    end
```

ProcessList 根据设备 RAM 计算 minfree 级别：

```java
// frameworks/base/services/core/java/com/android/server/am/ProcessList.java
// (minfree level computation, abbreviated)
// Scale minfree levels based on device memory size
final long cachedAppMem = getMemLevel(CACHED_APP_MIN_ADJ);
// visibleAppThreshold, foregroundAppThreshold, etc. are derived
// from the device's total RAM and reported to the kernel/lmkd
```

### 8.8.6 进程生命周期与内存

理解进程生命周期状态如何映射到内存管理：

```mermaid
stateDiagram-v2
    [*] --> Created: Process fork'd from Zygote
    Created --> Foreground: Activity started/resumed
    Foreground --> Visible: Activity partially obscured
    Visible --> Perceptible: Service with notification
    Perceptible --> Background: Activity stopped
    Background --> Cached: No active components
    Cached --> Killed: lmkd kills

    Foreground --> Background: onStop
    Background --> Foreground: onRestart
    Cached --> Foreground: onRestart
    Background --> Cached: All components stopped

    state Foreground {
        [*] --> Active: oom_adj = 0
        Active --> [*]: Still using memory
        note right of Active: Full memory access<br/>No trim callbacks
    }

    state Cached {
        [*] --> LowPriority: oom_adj = 900-999
        LowPriority --> [*]: Candidate for killing
        note right of LowPriority: onTrimMemory COMPLETE<br/>should release everything
    }

    state Killed {
        [*] --> Destroyed: Memory reclaimed
        note right of Destroyed: Process gone<br/>Saved state in Bundle
    }
```

### 8.8.7 应用开发者最佳实践

应用开发者应实现 `onTrimMemory()` 以主动释放资源：

```java
public class MyApplication extends Application {
    @Override
    public void onTrimMemory(int level) {
        super.onTrimMemory(level);

        if (level >= TRIM_MEMORY_COMPLETE) {
            // Release ALL cached data
            clearImageCache();
            clearDatabaseCache();
            releasePooledConnections();
        } else if (level >= TRIM_MEMORY_MODERATE) {
            // Release most cached data
            trimImageCacheToHalf();
            clearDatabaseCache();
        } else if (level >= TRIM_MEMORY_BACKGROUND) {
            // Release non-essential cached data
            trimImageCacheToQuarter();
        } else if (level >= TRIM_MEMORY_UI_HIDDEN) {
            // UI is hidden; release UI-specific resources
            releaseLayoutInflaterCache();
            clearBitmapCacheForInvisibleViews();
        }
    }
}
```

关键指南：

1. **始终响应 `TRIM_MEMORY_UI_HIDDEN`** —— 这是应用不再可见的第一个信号。
2. **逐步释放缓存** —— 不要在 `TRIM_MEMORY_BACKGROUND` 时释放所有内容；应用可能还会回到前台。
3. **避免持有大位图** —— 使用 `Bitmap.recycle()` 或让 GC 处理。
4. **使用 `onLowMemory()`** 作为 API 14 之前的兼容性后备方案。
5. **定期分析** —— 使用 `adb shell dumpsys meminfo <package>` 验证裁剪回调是否有效。

### 8.8.8 ART 垃圾回收与内存

Android 运行时（ART）通过垃圾回收管理 Java/Kotlin 对象内存。关键内存空间：

```mermaid
graph TD
    subgraph "ART Heap Spaces"
        Main["Main Space<br/>(RegionSpace or BumpPointer)<br/>Most allocations"]
        LOS["Large Object Space<br/>Objects > 12 KB"]
        ImageSpace["Image Space<br/>Boot image classes<br/>(.art files)"]
        NonMoving["Non-Moving Space<br/>JNI globals, interned strings"]
        ZygoteSpace["Zygote Space<br/>Shared with all apps<br/>(CoW after fork)"]
    end

    subgraph "GC Algorithms"
        CC["Concurrent Copying (CC)<br/>Default collector<br/>Low pause, compacting"]
        CMS["Concurrent Mark-Sweep<br/>Legacy, non-compacting"]
    end

    Main --> CC
    LOS --> CC
    NonMoving --> CMS
```

ART 在以下情况下触发 GC：

- **堆增长**：当堆超过其当前目标大小时。
- **显式请求**：`System.gc()` 或 `Runtime.gc()`。
- **原生内存压力**：通过 `mallinfo()` 跟踪的原生分配。
- **后台转换**：当应用转到后台时，ART 执行压缩 GC 以减少碎片和内存占用。

---
## 8.9 内核内存特性（Kernel Memory Features）

### 8.9.1 KASAN（内核地址消毒器，Kernel Address Sanitizer）

KASAN 会检测内核代码中的越界访问和“释放后使用”（use-after-free）漏洞。它在 Android 的 debug/development 构建中启用：

```
CONFIG_KASAN=y
CONFIG_KASAN_GENERIC=y   # Software-based, slower but comprehensive
# or
CONFIG_KASAN_SW_TAGS=y   # ARM64 tag-based, faster
# or
CONFIG_KASAN_HW_TAGS=y   # Hardware MTE-based, minimal overhead
```

KASAN 通过维护一个“影子内存”（shadow memory）区域来记录每个内存字节的有效性。每 8 字节的真实内存，KASAN 使用 1 字节的影子内存来记录哪些字节是可访问的：

```mermaid
graph TD
    subgraph "KASAN Shadow Memory"
        Real["Real Memory<br/>8 bytes"]
        Shadow["Shadow Byte<br/>1 byte"]
    end

    Real --> Shadow

    subgraph "Shadow Values"
        V0["0x00: All 8 bytes valid"]
        V1["0x01-0x07: First N bytes valid"]
        VN["0xFC: Free'd by kfree"]
        VA["0xF1: Stack left redzone"]
        VB["0xF8: Stack use-after-scope"]
    end
```

### 8.9.2 MTE（内存标记扩展，Memory Tagging Extension）

ARM 的内存标记扩展（MTE），从 ARMv8.5 开始可用，提供了硬件辅助的内存安全。Android 是首个在全系统范围采用 MTE 的主要平台。

MTE 会为指针和内存分配同时分配一个 4 位的标记（tag，0-15）。硬件会在每次访问时检查指针标记是否与内存标记匹配：

```mermaid
graph LR
    subgraph "MTE-Tagged Pointer"
        Tag["Tag<br/>(4 bits)"]
        Addr["Virtual Address<br/>(60 bits)"]
    end

    subgraph "Physical Memory"
        MT1["Allocation 1<br/>Tag: 0x3"]
        MT2["Allocation 2<br/>Tag: 0x7"]
        MT3["Free memory<br/>Tag: 0xA"]
    end

    Tag -->|"Must match"| MT1

    style Tag fill:#ff9900,color:#000
    style MT1 fill:#ff9900,color:#000
```

Android 的 MTE 配置：

```
# Kernel config
CONFIG_ARM64_MTE=y
CONFIG_KASAN_HW_TAGS=y

# Per-process MTE mode (Android property)
arm64.memtag.process.<process_name>=sync   # Synchronous: crash on error
arm64.memtag.process.<process_name>=async  # Asynchronous: delayed reporting
arm64.memtag.process.<process_name>=off    # Disabled
```

MTE 模式：

| 模式 | 开销 | 检测方式 | 使用场景 |
|---|---|---|---|
| 同步（Synchronous） | ~3-5% | 违规时立即崩溃 | 测试、安全关键进程 |
| 非对称（Asymmetric） | ~1-2% | 读同步，写异步 | 部分设备的生产环境 |
| 异步（Asynchronous） | <1% | 通过 SIGSEGV 延迟报告 | 生产环境监控 |

### 8.9.3 GWP-ASan（概率守卫地址消毒器，Guarded With Probability - AddressSanitizer）

GWP-ASan 是一种概率性内存错误检测器，它会采样一小部分分配进行检测。与完整的 ASan 不同，它的运行时开销可以忽略不计，并且在 Android 生产构建中默认启用。

主要特性：

- **守卫页（Guard pages）**：被选中的分配会被放置到自己的页面中，并在前后设置守卫页，从而立即捕获溢出。
- **延迟释放（Delayed free）**：被释放的内存会被隔离，其页面会被标记为不可访问，从而捕获“释放后使用”。
- **概率性（Probabilistic）**：大约每 1000 次分配中只有 1 次会被守卫，使开销接近零。
- **崩溃报告（Crash reports）**：当检测到错误时，崩溃报告会包含分配和释放的回溯信息。

`libmemunreachable` 代码能识别 GWP-ASan 的映射：

```c++
// system/memory/libmemunreachable/MemUnreachable.cpp (line 258)
} else if (mapping_name == "[anon:libc_malloc]" ||
           android::base::StartsWith(mapping_name, "[anon:scudo:") ||
           android::base::StartsWith(mapping_name, "[anon:GWP-ASan")) {
    heap_mappings.emplace_back(*it);
}
```

通过 Android 清单文件配置：

```xml
<application android:gwpAsanMode="always">
    <!-- Enable GWP-ASan for this app's native code -->
</application>
```

或通过系统属性为系统进程配置：

```
# Enable for all system processes
persist.sys.gwp_asan.enable=true
```

### 8.9.4 Scudo：Android 的加固分配器

Scudo 是 Android 的默认内存分配器（从 Android 11 起取代 jemalloc）。它被设计为既快速又抗堆利用：

安全特性：

- **分块头部校验和（Chunk header checksums）**：每个分配都有一个校验和，用于检测损坏。
- **隔离区（Quarantine）**：最近被释放的块会被放入隔离区，以捕获“释放后使用”。
- **守卫页（Guard pages）**：在分配区域之间随机插入守卫页。
- **随机化（Randomization）**：分配地址被随机化，以挫败堆喷射（heap spraying）攻击。

性能特性：

- **每线程缓存（Per-thread caches）**：使用线程局部存储实现快速分配，无需加锁。
- **基于大小类（Size-class based）**：对常见大小使用固定大小的分配，减少碎片。
- **主分配器和二级分配器（Primary and secondary allocators）**：小分配使用主分配器（快速）；大分配直接使用 mmap。

```mermaid
graph TD
    subgraph "Scudo Allocator Architecture"
        App["Application malloc/free"]
        TCache["Per-Thread Cache<br/>(lock-free)"]
        Primary["Primary Allocator<br/>(size classes: 16B-64KB)<br/>Region-based"]
        Secondary["Secondary Allocator<br/>(>64KB)<br/>mmap-based"]
        Quarantine["Quarantine<br/>(delayed free)"]
    end

    App --> TCache
    TCache --> Primary
    TCache --> Secondary
    Primary --> Quarantine
    Secondary --> Quarantine

    subgraph "Security Checks"
        HC["Header Checksum"]
        AB["Alignment Check"]
        DC["Double-Free Detection"]
    end

    Primary --> HC
    Primary --> AB
    Quarantine --> DC
```

### 8.9.5 MTE 与 Android 内存栈的集成

MTE 与 Android 内存子系统的集成非常全面：

```mermaid
graph TD
    subgraph "MTE Integration Points"
        Scudo_MTE["Scudo Allocator<br/>- Tags each allocation<br/>- Re-tags on free<br/>- Checks on malloc/free"]
        Stack_MTE["Stack Protection<br/>- Compiler tags stack frames<br/>- Detects stack buffer overflow<br/>- Tags change per function call"]
        Heap_MTE["Heap Protection<br/>- Use-after-free detection<br/>- Buffer overflow detection<br/>- Double-free detection"]
        Kernel_MTE["Kernel MTE (KASAN_HW_TAGS)<br/>- Kernel heap tagging<br/>- Slab allocator integration<br/>- Near-zero overhead"]
    end

    subgraph "Configuration"
        Manifest["AndroidManifest.xml<br/>android:memtagMode"]
        SysProp["System property<br/>arm64.memtag.process.*"]
        BuildConfig["Build config<br/>SANITIZE_TARGET=memtag_heap"]
    end

    Manifest --> Scudo_MTE
    SysProp --> Scudo_MTE
    BuildConfig --> Kernel_MTE
```

Android 的 MTE 部署策略：

1. **第一阶段**（Android 12）：MTE 在受支持的硬件上可用，按应用选择加入。
2. **第二阶段**（Android 13-14）：在受支持的设备上，系统进程默认运行 MTE。
3. **第三阶段**（Android 15+）：扩展到更多进程，生产环境使用异步模式。

当 MTE 检测到错误时，故障会生成一个 `SIGSEGV`，其 `si_code` 为 `SEGV_MTEAERR`（异步）或 `SEGV_MTESERR`（同步）。崩溃报告会包含：

- 发生故障的地址及其标记。
- 预期的标记（来自内存分配）。
- 分配和（如果可用）释放的回溯信息。
- 这是缓冲区溢出、释放后使用还是其他违规。

### 8.9.6 内核同页合并（KSM，Kernel Same-page Merging）

KSM 会扫描内存中内容相同的页面，并利用写时复制（copy-on-write）将它们合并。这在 Android 上特别有益，因为内存中可能存在同一应用或库的多个实例：

```
# Enable KSM (if compiled into kernel)
echo 1 > /sys/kernel/mm/ksm/run
echo 100 > /sys/kernel/mm/ksm/sleep_millisecs
echo 1000 > /sys/kernel/mm/ksm/pages_to_scan

# Monitor KSM effectiveness
cat /sys/kernel/mm/ksm/pages_sharing    # Pages being shared
cat /sys/kernel/mm/ksm/pages_shared     # Unique pages shared
cat /sys/kernel/mm/ksm/pages_unshared   # Pages scanned but unique
```

在 Android 上，KSM 对以下场景最有效：

- 尚未产生差异的 Zygote fork 出的应用进程。
- 同一 WebView 内容的多个实例。
- 当多个应用使用相同库时，ART 的编译代码缓存。

### 8.9.7 透明大页（THP，Transparent Huge Pages）

THP 允许内核使用 2 MB 页面（在 ARM64 上）来代替 4 KB 页面，从而减少 TLB 未命中次数，并提升大型连续分配的性能：

```
# Android kernel typically enables THP selectively
CONFIG_TRANSPARENT_HUGEPAGE=y
echo madvise > /sys/kernel/mm/transparent_hugepage/enabled
```

在 Android 上，THP 通常被设置为 `madvise` 模式，意味着只有显式通过 `madvise(MADV_HUGEPAGE)` 标记的内存区域才会使用大页。这可以防止因自动大页提升而导致意外的内存膨胀。

---
## 8.10 mmd：内存管理守护进程（Memory Management Daemon）

Android 17 之前，ZRAM 由 `swapon_all` init 内建命令设置，并由 `system_server` 内部的特定逻辑维护，各项控制开关分散于 `config.xml` 覆盖层（`config_zramWriteback`）和 `ro.zram.*` 系统属性中。Android 17 将这一切整合进一个原生 Rust 守护进程——内存管理守护进程（`mmd`），其设计目标是集中化 ZRAM 配置，并将交换管理从 `system_server` 中分离出来（`system/memory/mmd/README.md`）。

**源码目录**：`system/memory/mmd/`（Rust）

| 文件 | 用途 |
|---|---|
| `README.md` | 设计概览及完整的 `mmd.zram.*` 属性参考 |
| `mmd.rc` | `mmd` 与 `mmd_setup` 服务的 init 定义 |
| `src/main.rs` | 守护进程入口；注册 `mmd` Binder 服务 |
| `aidl/android/os/IMmd.aidl` | `IMmd` Binder 接口 |
| `aidl/android/os/IMmdProcessWritebackCallback.aidl` | 按进程写回完成回调 |
| `src/service.rs` | `MmdService` Binder 实现及工作队列 |
| `src/zram/setup.rs` | 首次启动时 ZRAM 设备创建与 `swapon` |
| `src/zram/writeback.rs` | 空闲页面写回策略 |
| `src/zram/recompression.rs` | 重压缩策略 |
| `src/zram/idle.rs` | 空闲页面年龄跟踪 |
| `src/zram/per_process_ioctls.rs` | 针对 zRAM 按进程 ioctl 的 Rust 封装 |
| `src/atom.rs` | 用于 ZRAM 遥测的 statsd atom 生产者 |
| `flags.aconfig` | `android.mmd.flags.mmd_enabled` 功能标志 |

### 8.10.1 为何需要专用守护进程

README 将动机归纳为两方面。首先，旧的配置方式碎片化严重：zRAM 大小、压缩算法和写回散布于 init 内建命令、覆盖层资源以及一系列只读属性中，导致各设备调校困难，且添加新特性（例如重压缩）颇为不便。将逻辑集中到单一守护进程中，可使配置界面统一，并提供唯一的策略实施点。其次，交换管理是一个关注点分离问题：将其置于 `system_server` 中，会将一个核心的安全敏感服务与持续不断的交换维护工作耦合在一起。`mmd` 则将其剥离到一个精简的专用进程中。

`mmd` 受 AConfig 标志（`android.mmd.flags.mmd_enabled`，`system/memory/mmd/flags.aconfig`）控制。由于 init 的 `on property` 触发器无法直接读取 AConfig 标志，`mmd.rc` 在 `sys.boot_completed=1` 时运行 `mmd --set-property`，将该标志值复制到 `mmd.enabled_aconfig` 系统属性中，后续启动序列便以此属性为判断依据。

### 8.10.2 mmd 与 mmd_setup 服务

`mmd.rc` 定义了两个具有不同权限级别的 init 服务：

mmd 与 mmd_setup 之间的 init 服务拆分

```mermaid
graph TD
    BootComplete["sys.boot_completed=1"] --> SetProp["exec /system/bin/mmd --set-property<br/>(copies AConfig flag to<br/>mmd.enabled_aconfig)"]
    SetProp --> FlagCheck{"mmd.enabled_aconfig<br/>== true?"}
    FlagCheck -->|"no"| Idle["mmd stays disabled"]
    FlagCheck -->|"yes"| StartSetup["start mmd_setup<br/>(user root, oneshot)"]
    StartSetup --> Setup["Create zram devices,<br/>mkswap, swapon,<br/>set up writeback loop device"]
    Setup --> SetupDone["mmd.setup_complete=true"]
    SetupDone --> EnableMmd["enable mmd<br/>(user mmd, CAP_SYS_NICE)"]
    EnableMmd --> Service["mmd MmdService<br/>handles maintenance"]

    style Setup fill:#cc8844,color:#000
    style Service fill:#44cc44,color:#000
```

- **`mmd_setup`** 以 `root` 身份运行，是一个 `oneshot` 服务。ZRAM 激活需要对 `/dev/loop-control` 及一系列 zram sysfs 节点的写入权限；与其将这些权限授予长期存活的守护进程，不如让一次性设置以高权限运行后退出。它根据 `mmd.zram.size`（字节数，或 RAM 百分比，默认 `50%`）设置设备大小，选择压缩算法，执行 `mkswap`，并调用 `swapon`。
- **`mmd`** 以非特权用户 `mmd` 身份运行，仅保留 `CAP_SYS_NICE` 能力（按进程写回所需）。它仅在 `mmd.setup_complete=true` 之后启动，负责后续的维护工作。

`mmd_setup` 在 `swapon` 标志中通过 `SWAP_FLAG_PREFER` 封装了可选的交换优先级（`system/memory/mmd/src/zram/setup.rs`），Android 17 支持通过 `mmd.zram.num_devices` 及对应各设备的属性列表配置多个 zram 设备。`mmd` 守护进程在 `system/memory/mmd/src/main.rs` 中以名称 `mmd` 注册其 Binder 服务。

### 8.10.3 通过 Binder 进行 ZRAM 维护

由 `mmd` 接管 ZRAM 后，周期性维护（空闲页面写回和重压缩）不再由 `system_server` 自身的定时器驱动。取而代之的是，`system_server` 调度一个 `JobService`（`frameworks/base/services/core/java/com/android/server/memory/ZramMaintenance.java`），当经过足够时间、设备空闲且电量不低时触发，然后向 `mmd` 发送单向的*提示*：

```java
// frameworks/base/services/core/java/com/android/server/memory/ZramMaintenance.java
IBinder binder = ServiceManager.getService("mmd");
IMmd mmd = IMmd.Stub.asInterface(binder);
// ...
if (checkStatus && !mmd.isZramMaintenanceSupported()) {
    // device does not use zram; nothing to do
}
mmd.doZramMaintenanceAsync();
```

`IMmd` 接口刻意设计为单向异步：`mmd` 将来自外部的所有请求均视为*提示*，并应用自己的策略，因此调用方绝不会阻塞于此接口（`system/memory/mmd/aidl/android/os/IMmd.aidl`）。当维护提示到达时，`mmd` 根据 `mmd.zram.writeback.*` 和 `mmd.zram.recompression.*` 策略属性以及设备近期内存使用情况，决定是否将空闲页面写回、采用更高效的算法（默认 `zstd`）重压缩页面，或者不执行任何操作。空闲页面年龄在最小和最大界限之间动态计算，而非使用单一固定阈值（`system/memory/mmd/src/zram/idle.rs`）。

一个微妙的正确性考量：空闲页面跟踪依赖于内核特性（`CONFIG_ZRAM_TRACK_ENTRY_ACTIME` 或 `CONFIG_ZRAM_MEMORY_TRACKING`）。当内核缺失该特性时，`mmd` 会退而在启动时将*所有* zram 页面标记为空闲，并跳过后续轮次，直到必需的空闲时长已流逝（`system/memory/mmd/README.md`，“Zram idle pages tracking”节）。

### 8.10.4 按进程写回与预取

Android 17 中真正新颖的低内存能力是*按进程*的 ZRAM 操作。全设备空闲页面写回会移出恰好处于冷态的页面；按进程写回则允许框架针对单个进程的压缩页面进行操作，这在特定缓存应用不太可能很快恢复时非常有用。`IMmd` 接口为此增加了三个方法（`system/memory/mmd/aidl/android/os/IMmd.aidl`）：

```aidl
// system/memory/mmd/aidl/android/os/IMmd.aidl
boolean supportsProcessMemoryZramOps();
oneway void asyncWritebackProcessZramMemory(in ParcelFileDescriptor pidfd,
                                            in IMmdProcessWritebackCallback cb);
oneway void asyncPrefetchProcessZramMemory(in ParcelFileDescriptor pidfd);
```

- **`asyncWritebackProcessZramMemory(pidfd, cb)`** 将目标进程驻留在 zRAM 中的页面推送到写回后备设备，并通过 `IMmdProcessWritebackCallback.onProcessMemoryWritebackComplete()` 报告 `WritebackStatus` 以及写入字节数。状态枚举区分 `SUCCESS`、`FAILURE_DEVICE_FULL`、`FAILURE_UNSUPPORTED` 和 `FAILURE_OTHER`（`system/memory/mmd/aidl/android/os/IMmdProcessWritebackCallback.aidl`）。
- **`asyncPrefetchProcessZramMemory(pidfd)`** 是其逆操作：它将进程已被写回的页面拉回压缩池中，旨在缓存应用即将恢复前执行，以免恢复过程因后备设备读取而停滞。

进程通过 `pidfd` 而非原始 PID 标识，这与 lmkd 的收割器一样，消除了 PID 重用竞态。这些操作底层利用了新的 zRAM 内核 ioctl（`ZRAM_ANDROID_IOC_PROCESS_WRITEBACK_CMD` 和 `..._PREFETCH_CMD`，魔数 `0xBB`），包装在 `system/memory/mmd/src/zram/per_process_ioctls.rs` 中。

调用方是 `CachedAppOptimizer`（`frameworks/base/services/core/java/com/android/server/am/CachedAppOptimizer.java`），即掌握应用冻结器的同一个 ActivityManager 组件。它首先调用 `supportsProcessMemoryZramOps()` 以了解设备是否支持此特性，然后对已冻结的进程调用 `asyncWritebackProcessZramMemory()`，将冻结决策镜像到交换子系统中。

mmd 按进程 ZRAM 写回与预取流程

```mermaid
sequenceDiagram
    participant CAO as CachedAppOptimizer (AMS)
    participant MMD as mmd MmdService
    participant Queue as Two-level work queue
    participant ZRAM as zram device + backing dev

    CAO->>MMD: asyncWritebackProcessZramMemory(pidfd, cb)
    MMD->>Queue: enqueue Writeback on other_work (low priority)
    Note over CAO,MMD: Later, app about to resume
    CAO->>MMD: asyncPrefetchProcessZramMemory(pidfd)
    MMD->>Queue: enqueue on prefetch_work (high priority)<br/>cancel pending writeback for same pidfd
    Queue->>ZRAM: PROCESS_PREFETCH ioctl
    ZRAM-->>MMD: pages pulled back into compressed pool
    MMD->>CAO: onProcessMemoryWritebackComplete (if cancelled: SUCCESS)
```

内部实现上，`MmdService` 运行着两级工作队列（`system/memory/mmd/src/service.rs`）：预取请求进入高优先级的 `prefetch_work` 双端队列，而写回和周期性维护进入低优先级的 `other_work` 双端队列。关键之处在于，为某个进程入队预取时，会取消该进程所有尚未处理的写回（通过 `pidfds_likely_equals` 匹配），这样恢复操作永远不会与即将驱逐正在预取页面的写回操作发生竞态。

### 8.10.5 mmd 作为 statsd 生产者

`mmd` 通过 `statslog_rust` 向 statsd 上报其自身的 ZRAM 遥测数据（`system/memory/mmd/src/atom.rs`）：设置服务上报 `ZramSetupExecuted`，维护过程上报 `ZramMaintenanceExecuted`、`ZramMmStatMmd`、`ZramIoStatMmd` 和 `ZramBdStatMmd`。这意味着 `lmkd` 从 `/sys/block/zram0/` 读取的相同压缩比、写回及 I/O 统计信息，如今也作为结构化指标呈现，因此设备集群的交换行为可以像 lmkd 终止事件一样，在设备之外进行分析。

### 8.10.6 与 lmkd 及 pmgd 的关系

`mmd` 不做出终止决策。它掌控的是交换的*形态*：zRAM 的大小、压缩算法，以及哪些页面被写回或重压缩。`lmkd`（见第 8.2 节）仍然是在全局内存压力下决定*哪个进程死亡*的组件，并在计算易得内存时继续从 sysfs 读取原始 zRAM 统计信息（见第 8.4.4 节）。二者互补：`mmd` 通过良好地管理压缩交换来扩大有效内存预算，而 `lmkd` 在预算耗尽时强制执行。

第三个守护进程，进程内存监护器（Process Memory Guardian，`pmgd`，`system/memory/guardian/`），在概念上介于两者之间。`lmkd` 和 `mmd` 关注的是*系统级*内存，而 `pmgd` 则监视*个别*命名进程：它通过 cgroup-v2 的 `memory.events` 文件使用 `inotify`，在受监控进程超过其 `memory.high` 阈值时进行检测，等待可配置的回收宽限期，若进程持续超过限制或超出硬性 `anon_limit_in_mb`，则终止该进程（并在此之前发出一份 statsd 内存 atom）。其目标列表和限制由厂商通过 `/vendor/etc/pmgd/config.json` 提供，且通过 `/data/misc/pmgd/history.json` 限制每次启动期间每个目标仅被终止一次，以避免启动循环。由于 `pmgd` 主要是一种进程生命周期与稳定性机制，而非交换机制，本书在第 29 章（第 29.14 节）对其进行记述；其关键文件是 `system/memory/guardian/README.md`。
## 8.11 从 4 KB 到 16 KB 页面大小的迁移

Android 在 ARM64 上历来使用 4 KB 的硬件页面大小（Page Size）。Android 17 推动平台向 16 KB 页面大小迁移，以少量内存开销换取可观的性能提升：更大的页面意味着映射同等内存所需的页表项更少，因此 TLB 能覆盖更多工作集，内核遍历的页表层级也更短。本节涵盖内存子系统上的后果；第 7 章介绍 bionic 动态链接器在更大页面大小下如何加载 ELF 段，第 18 章则介绍 ART 侧的影响。

### 8.11.1 “页面大小”涉及的范围

页面大小几乎是所有内存操作的粒度，因此它的改变会带来广泛影响：

```mermaid
graph TD
    PageSize["System page size<br/>(4 KB or 16 KB)"]

    PageSize --> Mmap["mmap alignment<br/>(offsets, lengths<br/>round to page size)"]
    PageSize --> ELF["ELF segment loading<br/>(p_align must allow<br/>system page size)"]
    PageSize --> Reclaim["Reclaim/swap unit<br/>(pages compressed,<br/>evicted, swapped whole)"]
    PageSize --> Metrics["Memory accounting<br/>(RSS/PSS counted<br/>in page multiples)"]
    PageSize --> Guard["Guard pages and<br/>allocator size classes"]

    style PageSize fill:#4488cc,color:#fff
```

如果用户态代码硬编码了 `4096` 而没有查询 `getpagesize()` / `sysconf(_SC_PAGESIZE)`，那么在 16 KB 内核上就会出错：`mmap` 的偏移和长度必须是*运行时*页面大小的整数倍，而 `mprotect` 在小于页面大小的范围上会被静默向上对齐。平台自身的库已经对此进行了审计；例如，链接器从 `kPageSize` 而不是字面常量推导对齐值（参见第 7 章）。

### 8.11.2 对内存子系统的影响

更大的页面大小会改变本章前面介绍的多项机制：

| 机制 | 16 KB 页面的影响 |
|---|---|
| 按需调页（Demand paging） | 每次次要/主要缺页异常会调入 16 KB 而非 4 KB，降低缺页次数，但增加了每次缺页提交的内存量 |
| zRAM / 交换 | 交换单元变大；单个压缩槽（slot）现在容纳一个 16 KB 页面，改变了 zsmalloc 的大小类行为和 `lmkd` 读取的 orig/compr 统计 |
| RSS/PSS 统计 | 所有 `/proc/[pid]/smaps`、`statm` 和 `dumpsys meminfo` 数据都以更大的页面倍数进行计数，因此每个映射的最小可报告内存占用量上升 |
| 页缓存（Page cache） | 文件后备页面以 16 KB 为单位进行缓存和淘汰，每次缺页可能读取更多数据，但对于小文件会造成更多浪费 |
| lmkd 水位线 | 内核的 zone 水位线和 `totalreserve_pages`（8.1.4 节）以页数为单位；`lmkd` 的计算基于页数，已经能自动缩放，但每页对应的字节值会改变 |

由于 `lmkd`、`libmeminfo` 和 `mmd` 都是基于从内核读取的*页数*进行逻辑判断，而不是假定固定的每页字节常量，因此它们无需算术改动就能继续在 16 KB 内核上工作。可见差异体现在绝对字节数值上：相同页数现在表示四倍的字节量。

### 8.11.3 兼容性与发布推广

16 KB 内核只能运行那些 ELF 段对齐后允许 16 KB 加载的应用和原生库。为平滑迁移：

- **构建对齐**：原生库以最大页面大小对齐方式构建，使得同一个二进制文件能在 4 KB 和 16 KB 内核上正确加载。
- **链接器段扩展与填充**：bionic 链接器会在加载时扩展或填充段，以满足更大的对齐要求，并提供一个按应用设置的兼容性属性，以便对旧代码选择退出（第 7 章详细介绍了 `ProtectedDataGuard`、段扩展和页面大小兼容性属性）。
- **模拟器与开发设备**：Android 17 提供了 16 KB 的系统镜像和模拟器目标，开发者可以在默认启动 16 KB 内核的硬件上市前进行测试。

页面大小在运行时是可以观察到的：

```shell
# Query the running kernel's page size
adb shell getconf PAGE_SIZE
# 4096 on a 4 KB kernel, 16384 on a 16 KB kernel
```

对应用开发者而言，实际规则很简单：永远不要假定 4096。在运行时查询页面大小，将 `mmap`/`mprotect` 的参数对齐到该值，并使用工具链默认的 16 KB 对齐方式构建原生代码，这样生成的 `.so` 文件就能在任一内核上加载。

为了量化这种权衡而非停留在抽象讨论，Android 17 增加了 `amemdiff`（位于 `system/memory/amemdiff/`），一个主机侧的 Python 工具，用于测量 4 KB 与 16 KB 页面大小配置下的内存影响。它通过 ADB 连接两台设备（一台启动 4 KB 内核，另一台启动 16 KB 内核），施加一组固定的设备配置以抑制差异，驱动如默认的 `SteadyStateWorkload` 等工作负载，并反复通过 `/proc/meminfo` 和 `showmap` 对每台设备进行探测。随后它会输出每台设备的 CSV 文件以及均值和均值差文件，开发者可以直接看出在相同工作负载下，更大的页面大小带来了多少额外 RAM 开销，以及碎片化发生在何处。使用 `m amemdiff` 构建会生成一个主机二进制文件（`out/host/linux-x86/bin/amemdiff`）；其设计文档位于 `system/memory/amemdiff/README.md`。由于它是一个测量工具而非设备端守护进程，在验证设备向 16 KB 页面迁移时，它能用具体数据补充上述基于页数的分析推理。
## 8.12 内存限制器（Memory Limiter）

Android 17 新增了一个 `system_server` 服务 `MemoryLimiter`，通过 cgroup v2 限制单个应用进程可使用的内存（`frameworks/base/services/core/java/com/android/server/am/MemoryLimiter.java`）。它与第 8.10 节介绍的守护进程不同：`mmd` 调节交换空间（swap），`lmkd` 在全局内存压力下决定终止哪个进程，而 pmgd（第 29.14 节）监控少量供应商命名的进程。`MemoryLimiter` 则对*每一个*应用进程施加预算，并根据该进程的 ActivityManager 状态推导预算。该服务由 `ActivityManagerService` 拥有，后者通过 `MemoryLimiter.getDefaultMemoryLimiter()` 构造其实例，并在系统启动后调用 `onSystemReady()`。

### 8.12.1 Java 服务与原生工作线程

`MemoryLimiter` 分为两层：`am` 包中的 Java 类追踪进程状态及配置，并通过 JNI 将进程信息下发给原生工作线程（`frameworks/base/services/core/jni/com_android_server_am_MemoryLimiter.cpp`）。原生层负责 cgroup 交互：将限制值写入 cgroup v2 文件，并使用 `inotify`（`IN_MODIFY`）监视每个进程的 `memory.events` 文件以获知限制何时触发，然后通知 Java 层。文档注明该类非线程安全；AMS 在持有 AMS 锁时调用它。由于原生侧持有 cgroup 监视描述符，实例会分配原生资源，仅在关闭时释放，生产环境中这发生在 `system_server` 退出时。

它编程的两个 cgroup v2 属性是 `memory.high`（软限制，当超越时会节流进程并触发内核回收）和 `memory.swap.max`（进程交换空间的上限）。关于交换属性的名称，源码存在不一致：原生工作线程写入 `memory.swap.max`（实际限制交换空间的文件），而 Java 层的字符串和注释称其为 `memory.swap.high`。原生工作线程会在编程的 `memory.high` 上增加一个余量，并使用 10 MB 的滞回区间：一旦内存和交换空间事件均已触发，它便不再依赖该进程的 cgroup 事件，转而进行轮询；只有当进程回落至限制值以下后，才重新启用事件。

### 8.12.2 按状态施加的限制

`MemoryLimiter` 仅监视应用进程（`uid >= FIRST_APPLICATION_UID`，即 10000）；系统 UID 被豁免，因此核心服务绝不会被限制。它将每个进程的 `ActivityManager.ProcessState` 映射到以下四种限制类别之一：

| 限制类别 | `memory.high` | `memory.swap.max` |
|---|---|---|
| 无限制（`PERSISTENT`, `PERSISTENT_UI`） | 无限制 | 无限制 |
| 可见（`TOP`, `BOUND_TOP`, `IMPORTANT_FOREGROUND`, `TOP_SLEEPING`） | 配置 `memVisible` | 配置 `swapVisible` |
| 不可见（前台服务、`SERVICE`、`RECEIVER`、`HOME`、`BACKUP` 等） | 配置 `memNotVisible` | 配置 `swapNotVisible` |
| 缓存（`CACHED_*`） | 保持不变 | 无限制 |

当进程超出其 `memory.high` 或 `memory.swap.max` 时，原生层报告越限，Java 层则发出 statsd 原子（每个进程一个）和一行日志。此外还存在第三种、更为强力的动作：如果进程的匿名内存与交换空间之和超出其 `memory.high` 与 `memory.swap.max` 之和，`MemoryLimiter` 会发出第三个原子，通过 ProfilingManager 服务通知进程以便其捕获诊断信息，并在 30 秒延迟（`KILL_DELAY_MS`）后终止该进程。

### 8.12.3 配置与标志

该服务由可选的供应商 XML 文件 `/vendor/etc/memory-limiter-config.xml` 配置，文件有效性由 `frameworks/base/services/core/xsd/memory-limiter-config/memory-limiter-config.xsd` 校验。若文件缺失，`MemoryLimiter` 将被禁用；若文件存在但无效，服务会抛出致命异常。文件包含一个 `<version>`（必须为 1）和由 `<limitSet>` 条目构成的 `<configList>`。每个 `limitSet` 具有 `minimumRequiredMemTotal` 以及四个以 MiB 为单位的数值（`memVisible`/`memNotVisible`/`swapVisible`/`swapNotVisible`）；启动时 `MemoryLimiter` 选择 `minimumRequiredMemTotal` 不大于设备总内存且值最大的条目，因此一部 14 GB 的手机和一部 10 GB 的手机从同一文件获得不同的预算。若无适用条目，服务保持禁用，这不视作错误。

该功能由 `system_performance` 命名空间下的 aconfig 标志控制（`frameworks/base/services/core/java/com/android/server/am/flags.aconfig`，包 `com.android.server.am`）：`memory_limiter_enable`（总开关）、`memory_limiter_default_app_limits` 和 `memory_limiter_trigger`（在内存越界事件上 ProfilingManager 的触发）。设计文档 `frameworks/base/services/core/java/com/android/server/am/MemoryLimiter.md` 还记载了一个强制开启的覆盖项 `com.android.server.am.memory_limiter_force_on`，用于绕过供应商文件（该文档本身的包名打印存在 `serve` 拼写错误）；该覆盖项未在 `flags.aconfig` 中声明。

### 8.12.4 运行时检查

`am memory-limiter`（由 `ActivityManagerShellCommand.runMemoryLimiter` 处理）在运行时暴露该服务。`am memory-limiter status` 打印监控是否开启、计算出的可见与不可见内存及交换空间限制、被监视的进程数以及事件计数。`am memory-limiter ignore <uid|all|none>` 临时排除某个 UID（或所有进程）使其不受限制，这在基准测试时很有用。`am memory-limiter manual <pid> <percent|none>` 用自定义百分比覆盖单个进程的限制，直至其下次改变状态或重启。
## 8.13 关键源文件参考

| 组件 | 路径 |
|---|---|
| lmkd 主实现 | `system/memory/lmkd/lmkd.cpp` |
| lmkd init 服务 | `system/memory/lmkd/lmkd.rc` |
| mmd 守护进程入口 / Binder 注册 | `system/memory/mmd/src/main.rs` |
| mmd Binder 接口 | `system/memory/mmd/aidl/android/os/IMmd.aidl` |
| mmd 每进程回写回调 | `system/memory/mmd/aidl/android/os/IMmdProcessWritebackCallback.aidl` |
| mmd 服务 / 工作队列 | `system/memory/mmd/src/service.rs` |
| mmd zRAM 设置 | `system/memory/mmd/src/zram/setup.rs` |
| mmd 每进程 zRAM ioctl | `system/memory/mmd/src/zram/per_process_ioctls.rs` |
| mmd init 服务 | `system/memory/mmd/mmd.rc` |
| mmd 设计 + 属性参考 | `system/memory/mmd/README.md` |
| ZramMaintenance JobService | `frameworks/base/services/core/java/com/android/server/memory/ZramMaintenance.java` |
| CachedAppOptimizer（每进程回写调用者） | `frameworks/base/services/core/java/com/android/server/am/CachedAppOptimizer.java` |
| Process Memory Guardian（pmgd） | `system/memory/guardian/README.md`（在第 29 章介绍） |
| Memory Limiter 服务（Java） | `frameworks/base/services/core/java/com/android/server/am/MemoryLimiter.java` |
| Memory Limiter 原生工作线程（JNI） | `frameworks/base/services/core/jni/com_android_server_am_MemoryLimiter.cpp` |
| Memory Limiter 配置模式 | `frameworks/base/services/core/xsd/memory-limiter-config/memory-limiter-config.xsd` |
| Memory Limiter 设计文档 | `frameworks/base/services/core/java/com/android/server/am/MemoryLimiter.md` |
| lmkd 协议定义 | `system/memory/lmkd/include/lmkd.h` |
| 进程收割器（Process reaper） | `system/memory/lmkd/reaper.cpp` |
| 看门狗（Watchdog） | `system/memory/lmkd/watchdog.cpp` |
| 查杀统计信息 | `system/memory/lmkd/statslog.h` |
| PSI 监控库 | `system/memory/lmkd/libpsi/psi.cpp` |
| PSI 头文件 | `system/memory/lmkd/libpsi/include/psi/psi.h` |
| ION 分配器（旧版，BufferAllocator 已不再使用） | `system/memory/libion/ion.c` |
| DMA-BUF 堆分配器 | `system/memory/libdmabufheap/BufferAllocator.cpp` |
| DMA-BUF 堆头文件 | `system/memory/libdmabufheap/include/BufferAllocator/BufferAllocator.h` |
| GraphicBufferAllocator | `frameworks/native/libs/ui/GraphicBufferAllocator.cpp` |
| GraphicBufferMapper | `frameworks/native/libs/ui/GraphicBufferMapper.cpp` |
| GraphicBuffer 头文件 | `frameworks/native/libs/ui/include/ui/GraphicBuffer.h` |
| libmemunreachable | `system/memory/libmemunreachable/MemUnreachable.cpp` |
| showmap 工具 | `system/memory/libmeminfo/tools/showmap.cpp` |
| procrank / librank | `system/memory/libmeminfo/tools/procrank.cpp` |
| smapinfo 库 | `system/memory/libmeminfo/libsmapinfo/smapinfo.cpp` |
| ProcessList（Java） | `frameworks/base/services/core/java/com/android/server/am/ProcessList.java` |
| AppProfiler（Java） | `frameworks/base/services/core/java/com/android/server/am/AppProfiler.java` |
| ComponentCallbacks2 | `frameworks/base/core/java/android/content/ComponentCallbacks2.java` |
| ActivityManagerService | `frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java` |
| libdmabufinfo | `system/memory/libmeminfo/libdmabufinfo/` |
| libmemevents | `system/memory/libmeminfo/libmemevents/` |
| procmem 工具 | `system/memory/libmeminfo/tools/procmem.cpp` |
| wsstop 工具 | `system/memory/libmeminfo/tools/wsstop.cpp` |
## 8.14 延伸阅读

为深入探索本章涵盖的主题，可参考以下资料：

### 内核文档
- Linux 内核源码中的 `Documentation/admin-guide/mm/` —— 内核内存管理子系统的全面文档，涵盖 zRAM、KSM、THP 和 hugetlbfs 等内容。
- `Documentation/admin-guide/cgroup-v2.txt` —— cgroup v2 内存控制器的文档。
- `Documentation/vm/` —— 内核虚拟内存（VM）子系统的设计文档。

### Android 相关资源
- `system/memory/lmkd/README.md` 中的 Android 源代码文档 —— lmkd 设计概览。
- `system/memory/mmd/README.md` —— 内存管理守护进程（Memory Management Daemon）的设计、完整的 `mmd.zram.*` 属性参考，以及空闲页追踪（idle-page tracking）、回写（writeback）和重压缩（recompression）策略。
- `system/memory/guardian/README.md` —— 进程内存守护进程（Process Memory Guardian daemon）、其执行流程以及厂商配置格式。
- Perfetto 文档（`https://perfetto.dev/docs/data-sources/memory-counters`）—— 用于内存跟踪分析的详细信息。
- Android CDD（兼容性定义文档）中针对不同设备类别的内存要求。

### 学术与业界参考
- Mel Gorman 所著的《Understanding the Linux Virtual Memory Manager》—— 关于 Linux 内核内存管理内部机制的权威参考资料。
- ARM 架构参考手册中关于内存标记扩展（MTE）的章节。
- LLVM 项目文档中的《Scudo Hardened Allocator》设计文档。
- Google Project Zero 博客中关于 MTE 部署与效果的博文。

### 相关 AOSP 章节
- 第 5 章（内核）介绍了内核启动流程及基础内核子系统。
- 第 7 章（Bionic 与 Linker）介绍了 C 库分配器（Scudo）以及从 4 KB 到 16 KB 页面大小过渡的链接器侧实现（段扩展、对齐及兼容性属性）。
- 第 13 章（图形渲染流水线）介绍了 GraphicBuffer 在显示流水线中的流动过程。
- 第 18 章（ART 运行时）介绍了垃圾回收算法与托管堆内部机制。
- 第 29 章（电源管理）在第 29.14 节介绍了进程内存守护进程（pmgd）以及内存管理与电源状态（挂起、打盹模式）之间的交互。
- 第 58 章（调试工具）介绍了其他调试技术，包括 Perfetto 与 systrace 的集成。

---
## 8.15 动手实践

本节提供实际操作练习，以探索 Android 的内存管理实践。

### 练习 54.1：观察 lmkd 的实际行为

在运行中的设备上监视 lmkd 的行为：

```shell
# 1. Watch lmkd log output
adb logcat -s lowmemorykiller:* lmkd:*

# 2. Check current lmkd configuration
adb shell getprop | grep ro.lmk

# 3. View the minfree levels set by AMS
adb shell getprop sys.lmk.minfree_levels

# 4. Monitor PSI pressure in real-time
adb shell "while true; do cat /proc/pressure/memory; sleep 1; echo '---'; done"

# 5. See all processes sorted by oom_score_adj
adb shell "for p in /proc/[0-9]*/oom_score_adj; do \
  pid=\$(echo \$p | cut -d/ -f3); \
  score=\$(cat \$p 2>/dev/null); \
  name=\$(cat /proc/\$pid/cmdline 2>/dev/null | tr '\0' ' '); \
  echo \"\$score \$pid \$name\"; \
done" | sort -n
```

### 练习 54.2：使用 dumpsys 分析内存

```shell
# 1. Get system-wide memory summary
adb shell dumpsys meminfo

# 2. Pick a specific app and analyze it
adb shell dumpsys meminfo com.android.systemui

# 3. Compare PSS vs RSS
adb shell dumpsys meminfo --oom

# 4. View procstats for background memory trends
adb shell dumpsys procstats --hours 3

# 5. Check Graphics buffer allocations
adb shell dumpsys SurfaceFlinger --dispsync | head -50
adb shell dumpsys meminfo --gpu
```

### 练习 54.3：使用 heapprofd 分析原生内存

```shell
# 1. Start heap profiling for a target app
adb shell perfetto \
  -c - --txt \
  -o /data/misc/perfetto-traces/heap_profile.perfetto-trace <<EOF
buffers: {
    size_kb: 65536
    fill_policy: RING_BUFFER
}
data_sources: {
    config {
        name: "android.heapprofd"
        target_buffer: 0
        heapprofd_config {
            sampling_interval_bytes: 4096
            process_cmdline: "com.android.systemui"
            shmem_size_bytes: 8388608
            block_client: true
        }
    }
}
duration_ms: 10000
EOF

# 2. Pull the trace
adb pull /data/misc/perfetto-traces/heap_profile.perfetto-trace .

# 3. Open in Perfetto UI: https://ui.perfetto.dev/
# Navigate to the "Heap Profile" track
# Use flamegraph view to identify allocation hotspots
```

### 练习 54.4：探索 zRAM

```shell
# 1. Check zRAM configuration
adb shell cat /sys/block/zram0/comp_algorithm
adb shell cat /sys/block/zram0/disksize

# 2. Check zRAM usage statistics
adb shell cat /sys/block/zram0/mm_stat
# Fields: orig_data_size compr_data_size mem_used_total ...

# 3. Calculate compression ratio
adb shell "mm_stat=\$(cat /sys/block/zram0/mm_stat); \
  orig=\$(echo \$mm_stat | awk '{print \$1}'); \
  compr=\$(echo \$mm_stat | awk '{print \$2}'); \
  echo \"Original: \$orig bytes\"; \
  echo \"Compressed: \$compr bytes\"; \
  echo \"Ratio: \$(echo \"scale=2; \$orig / \$compr\" | bc):1\""

# 4. Monitor swap activity
adb shell vmstat 1 10
# Watch the si (swap in) and so (swap out) columns
```

### 练习 54.4b：检查 mmd（Android 17 及以上版本）

```shell
# 1. Is mmd managing zRAM on this device?
adb shell getprop mmd.enabled_aconfig
adb shell getprop mmd.zram.enabled
adb shell getprop mmd.setup_complete

# 2. View mmd's effective zRAM configuration
adb shell getprop | grep '\[mmd.zram'

# 3. Confirm the mmd Binder service is registered
adb shell dumpsys -l | grep -w mmd
adb shell service check mmd

# 4. Watch mmd's maintenance activity
adb logcat -s mmd:*

# 5. Inspect writeback/recompression policy knobs
adb shell getprop | grep 'mmd.zram.writeback'
adb shell getprop | grep 'mmd.zram.recompression'
```

### 练习 54.5：检测不可达内存

```shell
# 1. Enable unreachable memory detection for a debug build
adb shell setprop libc.debug.malloc.options "backtrace"

# 2. Trigger a leak report for a process
adb shell dumpsys -t 600 meminfo --unreachable $(adb shell pidof com.android.systemui)

# 3. Interpret the output:
# - "X bytes in Y unreachable allocations" = potential leaks
# - Backtrace shows where the leaked memory was allocated
# - "referencing Z unreachable bytes" = transitive leak graph
```

### 练习 54.6：试验内存 Cgroup

```shell
# 1. Check cgroup version in use
adb shell mount | grep cgroup

# 2. List memory cgroup hierarchy
adb shell ls /dev/memcg/apps/

# 3. Check a specific app's memory usage in its cgroup
adb shell "uid=\$(dumpsys package com.android.settings | \
  grep userId= | head -1 | awk -F= '{print \$2}'); \
  echo \"UID: \$uid\"; \
  cat /dev/memcg/apps/uid_\$uid/memory.usage_in_bytes 2>/dev/null || \
  echo 'Cgroup not found (check if per-app memcg is enabled)'"

# 4. View cgroup memory statistics
adb shell cat /dev/memcg/apps/memory.stat
```

### 练习 54.7：监视图形内存

```shell
# 1. Check DMA-BUF allocation summary
adb shell cat /proc/dma_buf/bufinfo 2>/dev/null || \
  echo "DMA-BUF debug info not available"

# 2. View GraphicBuffer allocations
adb shell dumpsys SurfaceFlinger | grep -A 20 "GraphicBufferAllocator"

# 3. Check GPU memory usage
adb shell dumpsys gpu

# 4. List DMA-BUF heaps available on this device
adb shell ls /dev/dma_heap/
```

### 练习 54.8：触发并观察 onTrimMemory

创建一个包含以下代码的测试应用：

```java
public class MemoryTestActivity extends Activity {
    private static final String TAG = "MemoryTest";
    private List<byte[]> memoryHog = new ArrayList<>();

    @Override
    public void onTrimMemory(int level) {
        super.onTrimMemory(level);
        String levelName;
        switch (level) {
            case TRIM_MEMORY_RUNNING_MODERATE: levelName = "RUNNING_MODERATE"; break;
            case TRIM_MEMORY_RUNNING_LOW: levelName = "RUNNING_LOW"; break;
            case TRIM_MEMORY_RUNNING_CRITICAL: levelName = "RUNNING_CRITICAL"; break;
            case TRIM_MEMORY_UI_HIDDEN: levelName = "UI_HIDDEN"; break;
            case TRIM_MEMORY_BACKGROUND: levelName = "BACKGROUND"; break;
            case TRIM_MEMORY_MODERATE: levelName = "MODERATE"; break;
            case TRIM_MEMORY_COMPLETE: levelName = "COMPLETE"; break;
            default: levelName = "UNKNOWN(" + level + ")"; break;
        }
        Log.w(TAG, "onTrimMemory: " + levelName);

        // Release memory based on level
        if (level >= TRIM_MEMORY_BACKGROUND) {
            memoryHog.clear();
            Log.w(TAG, "Released all cached memory");
        }
    }
}
```

然后观察：

```shell
# Monitor trim callbacks
adb logcat -s MemoryTest:* ActivityManager:* lowmemorykiller:*

# Force a trim callback
adb shell am send-trim-memory com.example.memorytest RUNNING_LOW

# Navigate away from the app and watch for UI_HIDDEN
# Open multiple other apps to increase pressure
```

### 练习 54.9：在支持的硬件上检查 MTE

```shell
# 1. Check if MTE is available
adb shell cat /proc/cpuinfo | grep -i mte

# 2. Check MTE status for a process
adb shell cat /proc/$(adb shell pidof com.android.systemui)/status | grep Tagged

# 3. Check system-wide MTE configuration
adb shell getprop persist.arm64.memtag.default

# 4. Check per-process MTE overrides
adb shell getprop | grep memtag.process
```

### 练习 54.10：使用 Perfetto 追踪内存

```shell
# 1. Create a Perfetto trace config for comprehensive memory analysis
cat > /tmp/mem_trace_config.txt << 'CONFIGEOF'
buffers: {
    size_kb: 65536
    fill_policy: RING_BUFFER
}

# System-wide memory counters
data_sources: {
    config {
        name: "linux.sys_stats"
        target_buffer: 0
        sys_stats_config {
            meminfo_period_ms: 500
            meminfo_counters: MEMINFO_MEM_TOTAL
            meminfo_counters: MEMINFO_MEM_FREE
            meminfo_counters: MEMINFO_MEM_AVAILABLE
            meminfo_counters: MEMINFO_CACHED
            meminfo_counters: MEMINFO_SWAP_CACHED
            meminfo_counters: MEMINFO_ACTIVE
            meminfo_counters: MEMINFO_INACTIVE
            meminfo_counters: MEMINFO_SWAP_TOTAL
            meminfo_counters: MEMINFO_SWAP_FREE
            meminfo_counters: MEMINFO_DIRTY
            vmstat_period_ms: 500
            vmstat_counters: VMSTAT_PGSCAN_KSWAPD
            vmstat_counters: VMSTAT_PGSCAN_DIRECT
            vmstat_counters: VMSTAT_PGFAULT
            vmstat_counters: VMSTAT_PGMAJFAULT
            vmstat_counters: VMSTAT_WORKINGSET_REFAULT
            stat_period_ms: 500
        }
    }
}

# Per-process memory stats
data_sources: {
    config {
        name: "linux.process_stats"
        target_buffer: 0
        process_stats_config {
            scan_all_processes_on_start: true
            proc_stats_poll_ms: 2000
        }
    }
}

# LMK events via atrace
data_sources: {
    config {
        name: "linux.ftrace"
        target_buffer: 0
        ftrace_config {
            atrace_categories: "am"
            atrace_categories: "dalvik"
            atrace_apps: "*"
        }
    }
}

duration_ms: 60000
CONFIGEOF

# 2. Push config and start trace
adb push /tmp/mem_trace_config.txt /data/local/tmp/
adb shell perfetto \
  -c /data/local/tmp/mem_trace_config.txt \
  -o /data/misc/perfetto-traces/memory_analysis.perfetto-trace

# 3. While tracing, launch several apps to create memory pressure
# (manually open apps on the device)

# 4. Pull and analyze
adb pull /data/misc/perfetto-traces/memory_analysis.perfetto-trace .
echo "Open the trace at https://ui.perfetto.dev/"
echo "Look for:"
echo "  - Memory counter tracks (MemFree, SwapFree, etc.)"
echo "  - Process memory RSS/PSS trends"
echo "  - LMK kill events in the timeline"
echo "  - Correlation between memory drops and process kills"
```

### 练习 54.11：分析 DMA-BUF 分配

```shell
# 1. Check what DMA-BUF heaps are available
adb shell ls -la /dev/dma_heap/

# 2. View all DMA-BUF allocations system-wide
adb shell "cat /proc/dma_buf/bufinfo 2>/dev/null | head -50"

# 3. Check per-process DMA-BUF usage
adb shell "for pid in $(ls /proc/ | grep '^[0-9]'); do \
  dma_size=0; \
  if [ -d /proc/$pid/fdinfo ]; then \
    for fd in /proc/$pid/fdinfo/*; do \
      size=$(grep -s 'size:' $fd | awk '{print $2}'); \
      exp=$(grep -s 'exp_name:' $fd | awk '{print $2}'); \
      if [ -n '$exp' ] && [ -n '$size' ]; then \
        dma_size=$((dma_size + size)); \
      fi; \
    done; \
    if [ $dma_size -gt 0 ]; then \
      name=$(cat /proc/$pid/cmdline 2>/dev/null | tr '\0' ' '); \
      echo \"$pid ($name): $((dma_size / 1024)) KB DMA-BUF\"; \
    fi; \
  fi; \
done 2>/dev/null | sort -t: -k2 -n -r | head -20"

# 4. Monitor GraphicBufferAllocator state
adb shell dumpsys SurfaceFlinger | \
  sed -n '/GraphicBufferAllocator/,/^$/p'
```

### 练习 54.12：实时调查进程 OOM 分数

```shell
# 1. Create a monitoring script
cat > /tmp/oom_monitor.sh << 'SCRIPTEOF'
#!/system/bin/sh
echo "=== OOM Score Monitor ==="
echo "Press Ctrl+C to stop"
echo ""
while true; do
    echo "--- $(date) ---"
    printf "%-8s %-6s %-40s\n" "OOM_ADJ" "PID" "PROCESS"
    echo "-------- ------ ----------------------------------------"

    for p in /proc/[0-9]*/oom_score_adj; do
        pid=$(echo $p | cut -d/ -f3)
        score=$(cat $p 2>/dev/null)
        if [ -n "$score" ]; then
            name=$(cat /proc/$pid/cmdline 2>/dev/null | tr '\0' ' ' | cut -c1-40)
            if [ -n "$name" ]; then
                printf "%-8s %-6s %-40s\n" "$score" "$pid" "$name"
            fi
        fi
    done | sort -n | tail -30

    echo ""
    echo "Memory: $(grep MemFree /proc/meminfo) | $(grep SwapFree /proc/meminfo)"
    echo "PSI: $(cat /proc/pressure/memory | head -1)"
    echo ""
    sleep 5
done
SCRIPTEOF

adb push /tmp/oom_monitor.sh /data/local/tmp/
adb shell chmod 755 /data/local/tmp/oom_monitor.sh
adb shell /data/local/tmp/oom_monitor.sh
```

### 练习 54.13：比较内存指标

```shell
# Compare PSS, RSS, USS, and VSS for a single process
adb shell "pid=\$(pidof com.android.systemui); \
  echo '=== Memory Metrics for SystemUI (PID: '\$pid') ==='; \
  echo ''; \
  echo '--- From /proc/'\$pid'/status ---'; \
  grep -E 'VmSize|VmRSS|VmSwap|VmPeak|VmHWM|RssAnon|RssFile|RssShmem' \
    /proc/\$pid/status; \
  echo ''; \
  echo '--- From /proc/'\$pid'/statm (in pages) ---'; \
  statm=\$(cat /proc/\$pid/statm); \
  echo 'Total: '\$(echo \$statm | awk '{print \$1}')'  '; \
  echo 'RSS:   '\$(echo \$statm | awk '{print \$2}')'  '; \
  echo 'Shared:'\$(echo \$statm | awk '{print \$3}')'  '; \
  echo ''; \
  echo '--- From smaps_rollup ---'; \
  cat /proc/\$pid/smaps_rollup 2>/dev/null; \
  echo ''; \
  echo '--- From dumpsys meminfo ---'; \
  dumpsys meminfo \$pid | head -30"
```

### 练习 54.14：构建内存压力实验

编写一个 Shell 脚本，创建可控的内存压力并观察系统响应：

```shell
#!/system/bin/sh
# memory_pressure_test.sh
# WARNING: This will kill background apps. Run on a test device only.

echo "=== Memory Pressure Experiment ==="
echo "Starting baseline measurement..."

# Record baseline
BASELINE_FREE=$(cat /proc/meminfo | grep MemFree | awk '{print $2}')
BASELINE_CACHED=$(cat /proc/meminfo | grep "^Cached:" | awk '{print $2}')
echo "Baseline - Free: ${BASELINE_FREE} kB, Cached: ${BASELINE_CACHED} kB"

# Monitor PSI and lmk events in background
cat /proc/pressure/memory &
PSI_PID=$!

# Record lmkd kills
logcat -b events -s lowmemorykiller:* &
LOG_PID=$!

echo "Creating memory pressure (allocating anonymous pages)..."
# Use dd to consume memory (each block is 1MB)
for i in $(seq 1 100); do
    dd if=/dev/zero bs=1M count=1 2>/dev/null | cat > /dev/null &
    sleep 0.1
    FREE=$(cat /proc/meminfo | grep MemFree | awk '{print $2}')
    CACHED=$(cat /proc/meminfo | grep "^Cached:" | awk '{print $2}')
    echo "[$i] Free: ${FREE} kB, Cached: ${CACHED} kB"

    if [ "$FREE" -lt 50000 ]; then
        echo "Stopping - free memory critically low"
        break
    fi
done

# Cleanup
kill $PSI_PID $LOG_PID 2>/dev/null
echo "=== Experiment Complete ==="
```

### 练习 54.15：调查 lmkd 查杀历史

```shell
# 1. Parse recent lmkd kills from the event log
adb shell logcat -b events -d | grep lowmemorykiller | tail -20

# 2. Get detailed kill statistics
adb shell "logcat -b main -d | grep -E 'Kill.*oom_score_adj|lowmemorykiller' | tail -20"

# 3. Query lmkd kill counts via its socket interface
# (This requires a custom tool or using ProcessList's getKillCount())
adb shell dumpsys activity processes | grep -A5 "Kill Counts"

# 4. Analyze the pattern: what oom_adj levels are being killed?
adb shell "logcat -b main -d | grep 'Kill.*oom_score_adj' | \
  sed 's/.*oom_score_adj \([0-9]*\).*/\1/' | sort | uniq -c | sort -rn"

# 5. Check how much memory was freed by each kill
adb shell "logcat -b main -d | grep 'Kill.*to free' | \
  sed 's/.*to free \([0-9]*\)kB.*/\1/' | \
  awk '{sum+=\$1; count++} END {print \"Total freed: \" sum \"kB in \" count \" kills\"}'"
```

### 练习 54.16：使用 memtest 进行内存压力测试

```shell
# Build and push a simple memory stress tool
cat > /tmp/memstress.c << 'CEOF'
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <sys/mman.h>

int main(int argc, char *argv[]) {
    size_t chunk_mb = 10;
    size_t max_mb = 500;
    size_t total = 0;

    if (argc > 1) max_mb = atoi(argv[1]);
    if (argc > 2) chunk_mb = atoi(argv[2]);

    printf("Memory stress: allocating up to %zu MB in %zu MB chunks\n",
           max_mb, chunk_mb);

    while (total < max_mb) {
        size_t size = chunk_mb * 1024 * 1024;
        void *p = mmap(NULL, size, PROT_READ | PROT_WRITE,
                        MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
        if (p == MAP_FAILED) {
            printf("mmap failed at %zu MB\n", total);
            break;
        }
        // Touch every page to make it resident
        memset(p, 0xAA, size);
        total += chunk_mb;
        printf("Allocated %zu MB (total: %zu MB)\n", chunk_mb, total);

        // Read memory state
        FILE *f = fopen("/proc/meminfo", "r");
        if (f) {
            char line[256];
            while (fgets(line, sizeof(line), f)) {
                if (strncmp(line, "MemFree:", 8) == 0 ||
                    strncmp(line, "SwapFree:", 9) == 0) {
                    printf("  %s", line);
                }
            }
            fclose(f);
        }
        usleep(500000); // 500ms between allocations
    }

    printf("Holding %zu MB. Press Enter to release...\n", total);
    getchar();
    return 0;
}
CEOF

# Cross-compile for Android (requires NDK)
# $NDK/toolchains/llvm/prebuilt/linux-x86_64/bin/aarch64-linux-android30-clang \
#   -o /tmp/memstress /tmp/memstress.c -static

# Alternatively, use a pre-built test:
echo "Use 'adb shell am start-activity' to launch multiple heavy apps"
echo "Monitor with: adb logcat -s lowmemorykiller:* lmkd:*"
```

### 练习 54.17：审计内存安全特性

```shell
# 1. Check which security features are active
echo "=== Memory Security Audit ==="

# MTE status
adb shell "cat /proc/cpuinfo | grep -c 'mte' && \
  echo 'MTE: Hardware available' || echo 'MTE: Not available'"

# GWP-ASan status
adb shell "getprop libc.debug.gwp_asan.max_allocs"
adb shell "getprop persist.sys.gwp_asan.enable"

# Scudo configuration
adb shell "cat /proc/\$(pidof com.android.systemui)/maps | \
  grep -c 'scudo' && echo 'Scudo: Active' || echo 'Scudo: Not detected'"

# ASLR status
adb shell "cat /proc/sys/kernel/randomize_va_space"
# 2 = Full randomization (expected)

# Stack canary (compile-time, verify with binary inspection)
adb shell "readelf -s /system/bin/surfaceflinger 2>/dev/null | \
  grep -c '__stack_chk_fail' && \
  echo 'Stack canaries: Present' || echo 'Stack canaries: Check manually'"

# SELinux status
adb shell getenforce

echo ""
echo "=== Per-Process MTE Status ==="
adb shell "for p in /proc/[0-9]*/status; do \
  pid=\$(echo \$p | cut -d/ -f3); \
  tagged=\$(grep 'Tagged_addr_ctrl' \$p 2>/dev/null); \
  if [ -n \"\$tagged\" ]; then \
    name=\$(cat /proc/\$pid/cmdline 2>/dev/null | tr '\0' ' ' | cut -c1-30); \
    echo \"PID \$pid (\$name): \$tagged\"; \
  fi; \
done 2>/dev/null | head -20"
```

---
## 总结

Android 的内存管理是一个复杂的多层系统，从硬件页表（page tables）延伸到 Java 应用回调（application callbacks）。本章涵盖的关键组件：

```mermaid
graph TD
    subgraph "Hardware Layer"
        MMU["MMU / Page Tables"]
        MTE_HW["MTE (ARMv8.5+)"]
        TLB["TLB Cache"]
    end

    subgraph "Kernel Layer"
        VMM["Virtual Memory Manager"]
        PageCache["Page Cache"]
        Zones["Memory Zones"]
        zRAM["zRAM<br/>(compressed swap)"]
        DMABUF["DMA-BUF Heaps"]
        Memfd["memfd / ashmem"]
        PSI["PSI Framework"]
        Cgroups["Memory Cgroups"]
        KSM_K["KSM"]
    end

    subgraph "Native Layer"
        Scudo["Scudo Allocator"]
        GWPASan["GWP-ASan"]
        LMKD["lmkd<br/>(kill decisions)"]
        MMD["mmd<br/>(zRAM management)"]
        PMGD["pmgd<br/>(per-process guard)"]
        Gralloc["Gralloc HAL"]
        LibMem["libmemunreachable"]
        Heapprofd["heapprofd"]
    end

    subgraph "Framework Layer"
        AMS["ActivityManagerService"]
        ProcList["ProcessList"]
        AppProfiler_f["AppProfiler"]
        Dumpsys["dumpsys meminfo"]
    end

    subgraph "App Layer"
        TrimMem["onTrimMemory()"]
        ART_GC["ART Garbage Collector"]
        HWBuffer["HardwareBuffer"]
    end

    MMU --> VMM
    MTE_HW --> Scudo
    VMM --> PageCache
    VMM --> Zones
    VMM --> zRAM
    VMM --> DMABUF
    PSI --> LMKD
    Cgroups --> LMKD
    Cgroups --> PMGD
    zRAM --> MMD
    MMD --> zRAM
    LMKD --> AMS
    DMABUF --> Gralloc
    AMS --> ProcList
    AMS --> AppProfiler_f
    AMS --> MMD
    ProcList --> TrimMem
    Gralloc --> HWBuffer
```

关键要点：

1. **lmkd 是守护者（guardian）**——它通过 PSI（Pressure Stall Information，压力停滞信息）持续监控内存压力，并做出查杀决策，以防止系统范围的 OOM（Out Of Memory，内存不足）情况。

2. **OOM 分数创建了一个查杀层级（kill hierarchy）**——从原生守护进程（从不被查杀）到前台应用（很少被查杀），再到缓存进程（首先被查杀）。

3. **zRAM 扩展了有效 RAM**——通过在内存中压缩交换页（swap pages），Android 设备能够容纳比物理 RAM 原本允许的更多数据。在 Android 17 上，`mmd` 守护进程负责 zRAM 的搭建和维护（并增加了每个进程的回写/预取 `writeback/prefetch`），而 `pmgd` 在 lmkd 的系统级查杀基础上增加了每个进程的内存限制执行。

4. **图形内存是特殊的**——DMA-BUF/ION/Gralloc 栈处理着在 CPU、GPU 和其他硬件加速器之间共享内存的复杂需求。

5. **开发者拥有主动权**——正确实现 `onTrimMemory()` 回调能够通过减少进程查杀的需求，显著提升用户体验。

6. **内置安全机制**——MTE（Memory Tagging Extension，内存标记扩展）、GWP-ASan、KASAN（Kernel Address Sanitizer，内核地址消毒器）和 Scudo 提供了多层防御，抵御内存破坏漏洞。

---

### 架构原则

Android 内存管理的设计体现了几个核心原则：

**1. 主动优于被动**：与其等待内核的 OOM 查杀器（作为最后手段，可能查杀关键进程），lmkd 主动监控压力，并在情况变得危急之前查杀进程。

**2. 按重要性顺序查杀**：OOM 分数系统确保用户的使用体验得到保障——前台应用受到保护，而缓存在后台的进程最先被牺牲。

**3. 协作式内存管理**：`onTrimMemory()` 回调系统赋予应用自愿释放内存的机会，这比查杀更高效，因为进程无需重新启动。

**4. 纵深防御（Defense in depth）的安全措施**：MTE、GWP-ASan、KASAN 和 Scudo 提供了多层重叠保护。不单独依赖任何一种机制。

**5. 软硬件协同设计**：像 MTE 这样的特性需要硬件支持，但已深度集成到软件栈（Scudo、编译器、内核）中。同样，DMA-BUF 系统在硬件能力与软件分配策略之间架起了桥梁。

**6. 透明性与可观测性**：丰富的剖析工具（dumpsys、heapprofd、Perfetto、showmap、libmemunreachable）确保每个层面的内存行为都可被理解和调试。

### 常见陷阱

| 陷阱 | 现象 | 解决方案 |
|---|---|---|
| 未实现 `onTrimMemory()` | 应用在后台频繁被杀 | 实现内存裁剪回调以释放缓存 |
| 持有 Activity 的引用 | Dalvik 堆无限增长 | 使用 WeakReference，避免静态 Activity 引用 |
| 原生内存泄漏 | Native Heap 随时间增长 | 使用 heapprofd 找到分配点 |
| 位图缓存无界限 | Private Dirty 非常高 | 使用带大小限制的 LruCache |
| 后台服务过多 | 应用 oom_adj 值高却消耗内存 | 使用 WorkManager 替代常驻服务 |
| 大量 JNI 全局引用 | non-moving space 增长 | 不再需要时释放全局引用 |
| DMA-BUF 泄漏 | 图形内存不断增长 | 确保在 surface 销毁时释放 GraphicBuffer |
| 线程栈累积 | 栈内存随线程数量增长 | 使用有界大小的线程池 |