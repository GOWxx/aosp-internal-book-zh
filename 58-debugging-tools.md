# 第 58 章：调试与分析工具

Android 配备了丰富的调试和分析工具，其中大部分直接内建于 AOSP 中。与从外部附加的后市场解决方案不同，这些工具已融入平台：logd 是一个 init 服务，debuggerd 是编译到每个原生进程中的信号处理程序，Perfetto 数据源位于 SurfaceFlinger、ART 和内核内部，而 dumpsys 则与每个已注册的 Binder 服务通信。本章将逐层讲解每种工具——从实现它们的源码树，到平台工程师每天使用的命令行调用和分析工作流程。  

---
## 58.1 调试架构概述

### 58.1.1 完整调试栈

Android 的调试基础设施涵盖系统的每一层——从底层的内核跟踪点到顶层的 Android Studio GUI。下图提供了宏观视角。

```mermaid
graph TB
    subgraph "Developer Workstation"
        AS["Android Studio Profiler"]
        CLI["adb + CLI tools"]
        PerfUI["Perfetto UI (ui.perfetto.dev)"]
        WS["Winscope"]
    end

    subgraph "Host Tools"
        ADB["adb server"]
        SP_HOST["simpleperf report / FlameGraph"]
        TP["trace_processor_shell"]
    end

    subgraph "On-Device User Space"
        LOGD["logd"]
        TRACED["traced / traced_probes"]
        SIMPRF["simpleperf record"]
        HEAPPROFD["heapprofd"]
        DEBUGGERD["debuggerd / crash_dump"]
        TOMBSTONED["tombstoned"]
        DUMPSYS["dumpsys"]
        DUMPSTATE["dumpstate"]
        BUGREPORT["bugreport / bugreportz"]
    end

    subgraph "Framework Services"
        AMS["ActivityManagerService"]
        WMS["WindowManagerService"]
        SF["SurfaceFlinger"]
        SS["System Services (via Binder)"]
    end

    subgraph "Kernel"
        PERF_EVENTS["perf_events subsystem"]
        FTRACE["ftrace / tracefs"]
        KLOG["printk / kmsg"]
        PTRACE["ptrace"]
    end

    AS --> ADB
    CLI --> ADB
    PerfUI --> TP

    ADB --> LOGD
    ADB --> TRACED
    ADB --> SIMPRF
    ADB --> DUMPSYS
    ADB --> BUGREPORT
    ADB --> DEBUGGERD

    LOGD --> KLOG
    TRACED --> FTRACE
    SIMPRF --> PERF_EVENTS
    HEAPPROFD --> TRACED
    DEBUGGERD --> PTRACE
    DEBUGGERD --> TOMBSTONED
    DUMPSYS --> SS
    DUMPSTATE --> DUMPSYS
    DUMPSTATE --> LOGD

    WS --> SF
    WS --> WMS

    SP_HOST --> SIMPRF
    TP --> TRACED
```

### 58.1.2 设计原则

AOSP 的调试工具中反复出现几个主题：

1. **始终开启的低开销插桩（Instrumentation）。** 日志守护进程（logd）在每台设备上运行；跟踪器（atrace）标记编译到框架代码中；调试守护进程（debuggerd）信号处理程序在每个原生进程中注册。直到有监听者之前，开销为零或接近零。

2. **收集与分析分离。** Perfetto 将 `traced`（收集）与 `trace_processor`（分析）分离。simpleperf 将 `record` 与 `report` 分离。这使得可以在资源受限的设备上收集，在强大的工作站上分析。

3. **优先使用协议缓冲区（protobuf）的线格式。** 墓碑文件（Tombstones）、Perfetto 追踪数据和错误报告（bugreport）都使用 protobuf 作为结构化数据格式，文本渲染作为展示层。

4. **最小化特权。** 崩溃转储守护进程（crash_dump）在读取寄存器后丢弃能力；日志守护进程（logd）在提供日志数据前检查凭据；堆分析守护进程（heapprofd）使用安全增强型 Linux（SELinux）限制它可以分析的进程。

5. **服务管理器集成。** 服务诊断工具（dumpsys）通过 `IServiceManager` 枚举服务，每个服务实现自己的 `dump()` 方法——为数百个子系统提供统一的诊断接口。

### 58.1.3 工具选择指南

```mermaid
flowchart TD
    START["What are you debugging?"]
    START --> Q1{"App crash?"}
    Q1 -- "Native crash" --> TOMB["Read tombstone"]
    Q1 -- "Java crash" --> LOGCAT1["logcat: search for FATAL EXCEPTION"]
    Q1 -- "ANR" --> ANR["Read /data/anr/traces.txt"]

    START --> Q2{"Performance issue?"}
    Q2 -- "CPU bound" --> SIMPLEPERF["simpleperf record + report"]
    Q2 -- "GPU bound" --> GPU["RenderDoc / GAPID"]
    Q2 -- "Jank / frame drops" --> PERFETTO["Perfetto system trace"]
    Q2 -- "Memory leak" --> HEAP["heapprofd / Android Studio Memory Profiler"]

    START --> Q3{"System behavior?"}
    Q3 -- "Service state" --> DUMPSYS["dumpsys {service}"]
    Q3 -- "Window layout" --> WINSCOPE["Winscope"]
    Q3 -- "Full system snapshot" --> BUG["bugreportz"]
    Q3 -- "Log messages" --> LOGCAT2["logcat"]

    START --> Q4{"Kernel issue?"}
    Q4 -- "Scheduler" --> PERFETTO2["Perfetto + ftrace sched events"]
    Q4 -- "I/O" --> PERFETTO3["Perfetto + block I/O events"]
    Q4 -- "Driver" --> FTRACE["ftrace directly"]
```

### 58.1.4 常见传输机制

所有调试数据都必须从设备中取出。主要传输方式有：

| 传输方式 | 使用方 | 机制 |
|----------|--------|------|
| `adb logcat` | logd | Socket `/dev/socket/logdr` |
| `adb shell perfetto` | Perfetto | 写入 `/data/misc/perfetto-traces/` |
| `adb pull` | Tombstones | 文件位于 `/data/tombstones/` |
| `adb bugreport` | 转储状态工具（dumpstate） | 通过 adb 传输的 Zip 流 |
| `adb jdwp` | Java 调试器 | 通过 adb 的 JDWP 协议 |
| `adb forward` | 各种分析器 | TCP 端口转发 |

---
## 58.2 日志工具与日志子系统

### 58.2.1 架构概览

Android 的日志系统是平台中最古老且使用最频繁的调试工具之一。来自 Java 的每一个 `Log.d()` 调用、来自 C++ 的每个 `ALOGD()` 宏、以及来自内核的每个 `printk()`，最终都通过 `logd` 守护进程进行。

```mermaid
graph LR
    subgraph "Log Producers"
        APP["App (android.util.Log)"]
        FW["Framework (Slog)"]
        NATIVE["Native (ALOG*)"]
        KERNEL["Kernel (printk)"]
    end

    subgraph "Transport"
        LOGDW["/dev/socket/logdw<br/>(write socket)"]
        KMSG["/dev/kmsg"]
    end

    subgraph "logd Daemon"
        LL["LogListener"]
        LK["LogKlog"]
        LB["LogBuffer"]
        LS["LogStatistics"]
        COMP["CompressionEngine<br/>(Zstd/Zlib)"]
        PL["PruneList"]
        LR["LogReader"]
        CL["CommandListener"]
    end

    subgraph "Log Consumers"
        LOGCAT["logcat"]
        DUMPST["dumpstate"]
        APP2["App (logcat -f)"]
    end

    APP --> LOGDW
    FW --> LOGDW
    NATIVE --> LOGDW
    KERNEL --> KMSG

    LOGDW --> LL
    KMSG --> LK

    LL --> LB
    LK --> LB
    LB --> LS
    LB --> COMP
    LB --> PL
    LB --> LR

    CL --> LB

    LR --> LOGCAT
    LR --> DUMPST
    LR --> APP2
```

### 58.2.2 日志缓冲区与日志 ID

logd 维护了多个独立的环形缓冲区，每个缓冲区通过一个 `log_id_t` 枚举值来标识：

| 缓冲区 | log_id_t | 默认大小 | 用途 |
|--------|----------|---------|------|
| **main** | `LOG_ID_MAIN` | 256 KB | 通用应用日志 |
| **system** | `LOG_ID_SYSTEM` | 256 KB | 框架/系统日志 |
| **radio** | `LOG_ID_RADIO` | 256 KB | 电话栈 |
| **events** | `LOG_ID_EVENTS` | 256 KB | 二进制事件日志 |
| **crash** | `LOG_ID_CRASH` | 256 KB | 崩溃/ANR 跟踪 |
| **kernel** | `LOG_ID_KERNEL` | 256 KB | 内核消息（通过 kmsg） |
| **security** | `LOG_ID_SECURITY` | 256 KB | 安全审计事件 |

大小常量定义在 `system/logging/logd/LogSize.h` 中：

```cpp
// system/logging/logd/LogSize.h
static constexpr size_t kDefaultLogBufferSize = 256 * 1024;
static constexpr size_t kLogBufferMinSize = 64 * 1024;
static constexpr size_t kLogBufferMaxSize = 256 * 1024 * 1024;
```

缓冲区大小可以在运行时通过 `logcat -G <大小>` 调整，或者通过设置系统属性如 `persist.logd.size.main` 来调整。函数 `GetBufferSizeFromProperties()` 在 `LogBuffer::Init()` 期间读取这些属性。

### 58.2.3 LogBuffer 接口

`system/logging/logd/LogBuffer.h` 中的 `LogBuffer` 类定义了所有缓冲区实现必须满足的抽象接口：

```cpp
// system/logging/logd/LogBuffer.h
class LogBuffer {
  public:
    virtual ~LogBuffer() {}
    virtual void Init() = 0;

    virtual int Log(log_id_t log_id, log_time realtime, uid_t uid, pid_t pid,
                    pid_t tid, const char* msg, uint16_t len) = 0;

    virtual std::unique_ptr<FlushToState> CreateFlushToState(
        uint64_t start, LogMask log_mask) = 0;
    virtual bool FlushTo(
        LogWriter* writer, FlushToState& state,
        const std::function<FilterResult(log_id_t, pid_t, uint64_t,
                                         log_time)>& filter) = 0;

    virtual bool Clear(log_id_t id, uid_t uid) = 0;
    virtual size_t GetSize(log_id_t id) = 0;
    virtual bool SetSize(log_id_t id, size_t size) = 0;
    virtual uint64_t sequence() const = 0;
};
```

关键设计要点：

- **`Log()`** 是写入路径。它接收一条经过预验证的消息，该消息携带来自内核套接字凭证的标识信息（uid、pid、tid）。
- **`FlushTo()`** 是读取路径。它使用 `FlushToState` 遍历缓冲区以维护跨调用的位置，并应用一个过滤器回调，该回调返回 `FilterResult::kSkip`、`kStop` 或 `kWrite`。
- **`LogMask`** 是一个位掩码（`uint32_t`），用于选择读取器希望读取哪些缓冲区。常量 `kLogMaskAll = 0xFFFFFFFF` 表示选择所有缓冲区。

### 58.2.4 LogBufferElement：存储单元

每条日志消息都存储为一个 `LogBufferElement`，定义在 `system/logging/logd/LogBufferElement.h` 中：

```cpp
// system/logging/logd/LogBufferElement.h
class __attribute__((packed)) LogBufferElement {
  public:
    LogBufferElement(log_id_t log_id, log_time realtime, uid_t uid,
                     pid_t pid, pid_t tid, uint64_t sequence,
                     const char* msg, uint16_t len);

    uint32_t GetTag() const;
    bool FlushTo(LogWriter* writer);
    LogStatisticsElement ToLogStatisticsElement() const;

    log_id_t log_id() const;
    uid_t uid() const;
    pid_t pid() const;
    pid_t tid() const;
    uint16_t msg_len() const;
    const char* msg() const;
    uint64_t sequence() const;
    log_time realtime() const;

  private:
    const uint32_t uid_;
    const uint32_t pid_;
    const uint32_t tid_;
    uint64_t sequence_;
    log_time realtime_;
    char* msg_;
    const uint16_t msg_len_;
    const uint8_t log_id_;
};
```

`__attribute__((packed))` 确保了最小的内存开销——当你要存储数十万条消息时，每一个字节都很重要。该元素被设计为与套接字上传入的数据包布局相匹配。

当向读取器输出时，`FlushTo()` 会构造一个 `logger_entry` 头部：

```cpp
// system/logging/logd/LogBufferElement.cpp
bool LogBufferElement::FlushTo(LogWriter* writer) {
    struct logger_entry entry = {};
    entry.hdr_size = sizeof(struct logger_entry);
    entry.lid = log_id_;
    entry.pid = pid_;
    entry.tid = tid_;
    entry.uid = uid_;
    entry.sec = realtime_.tv_sec;
    entry.nsec = realtime_.tv_nsec;
    entry.len = msg_len_;
    return writer->Write(entry, msg_);
}
```

### 58.2.5 日志摄入：LogListener 与 LogKlog

有两条不同的路径将日志消息带入 logd：

**LogListener**（`system/logging/logd/LogListener.h`）通过 Unix 域套接字 `/dev/socket/logdw` 接收来自用户空间进程的消息。它同时支持同步读取和 io_uring 以获得更高的吞吐量：

```cpp
// system/logging/logd/LogListener.h
class LogListener {
  public:
    explicit LogListener(LogBuffer* buf);
    bool StartListener();
  private:
    void HandleDataUring();
    void HandleDataSync();
    void ProcessBuffer(struct ucred* cred, void* buffer, ssize_t n);
    bool InitializeUring();
    std::unique_ptr<IOUringSocketHandler> uring_listener_;
    int socket_;
    LogBuffer* logbuf_;
};
```

`ProcessBuffer()` 方法从套接字的辅助数据（`SCM_CREDENTIALS`）中提取发送者的凭证（`uid`、`gid`、`pid`），确保日志消息无法被伪造。

**LogKlog**（`system/logging/logd/LogKlog.h`）从 `/dev/kmsg` 读取内核消息并将其注入到 `LOG_ID_KERNEL` 缓冲区中。它还处理单调时间到实时时间的转换：

```cpp
// system/logging/logd/LogKlog.h
class LogKlog : public SocketListener {
    static log_time correction;
  public:
    static void convertMonotonicToReal(log_time& real) {
        real += correction;
    }
  protected:
    log_time sniffTime(const char*& buf, ssize_t len, bool reverse);
    pid_t sniffPid(const char*& buf, ssize_t len);
};
```

### 58.2.6 日志读取：LogReader 与 LogReaderThread

logd 的读取端服务于连接到 `/dev/socket/logdr` 的客户端。`LogReader`（`system/logging/logd/LogReader.h`）扩展了 `SocketListener`，并为每个连接的客户端创建一个 `LogReaderThread`：

```cpp
// system/logging/logd/LogReader.h
class LogReader : public SocketListener {
  public:
    explicit LogReader(LogBuffer* logbuf, LogReaderList* reader_list);
  protected:
    virtual bool onDataAvailable(SocketClient* cli);
  private:
    LogBuffer* log_buffer_;
    LogReaderList* reader_list_;
};
```

每个 `LogReaderThread` 维护自己的读取位置和过滤条件：

```mermaid
sequenceDiagram
    participant Client as logcat
    participant LR as LogReader
    participant LRT as LogReaderThread
    participant LB as LogBuffer

    Client->>LR: connect to /dev/socket/logdr
    LR->>LRT: create(log_mask, pid, start_time, tail)
    loop Continuous reading
        LRT->>LB: FlushTo(writer, state, filter)
        LB-->>LRT: FilterResult per entry
        LRT-->>Client: logger_entry + message
    end
    Note over LRT: Blocks on condition variable until new log arrives
    LB->>LRT: TriggerReader() via NotifyNewLog()
```

`LogReaderThread` 中的关键字段（来自 `system/logging/logd/LogReaderThread.h`）：

- **`tail_`**：用于 `-t N` / `-T N` 模式，表示要显示的最近行数。
- **`pid_`**：可选的 PID 过滤器（用于 `logcat --pid=<pid>`）。
- **`non_block_`**：如果为 true，则在转储后断开连接（用于 `logcat -d`）。
- **`skip_ahead_[]`**：每个缓冲区的跳过计数，用于当缓冲区溢出且旧条目被修剪，但读取器仍在引用它们时。
- **`deadline_`**：用于日志包装操作的 CLOCK_MONOTONIC 截止时间。

### 58.2.7 CommandListener：控制接口

`CommandListener`（`system/logging/logd/CommandListener.h`）在 `/dev/socket/logd` 提供了一个控制套接字，用于管理命令。它使用基于宏的模式来注册命令处理器：

```cpp
// system/logging/logd/CommandListener.h
#define LogCmd(name, command_string)                                \
    class name##Cmd : public FrameworkCommand {                     \
      public:                                                       \
        explicit name##Cmd(CommandListener* parent)                 \
            : FrameworkCommand(#command_string), parent_(parent) {} \
        int runCommand(SocketClient* c, int argc, char** argv);    \
      private:                                                      \
        CommandListener* parent_;                                   \
    }

    LogCmd(Clear, clear);
    LogCmd(GetBufSize, getLogSize);
    LogCmd(SetBufSize, setLogSize);
    LogCmd(GetStatistics, getStatistics);
    LogCmd(GetPruneList, getPruneList);
    LogCmd(SetPruneList, setPruneList);
    LogCmd(GetEventTag, getEventTag);
    LogCmd(Reinit, reinit);
```

这些命令支撑了 `logcat` 的管理操作：

| 命令 | logcat 等价命令 | 用途 |
|------|----------------|------|
| `clear` | `logcat -c` | 清空缓冲区 |
| `getLogSize` | `logcat -g` | 查询缓冲区大小 |
| `setLogSize` | `logcat -G <大小>` | 调整缓冲区大小 |
| `getStatistics` | `logcat -S` | 按 UID/PID 统计 |
| `getPruneList` | `logcat -p` | 列出修剪规则 |
| `setPruneList` | `logcat -P '<规则>'` | 设置修剪规则 |

### 58.2.8 日志统计与修剪

当缓冲区填满时，logd 必须决定丢弃哪些内容。`LogStatistics` 类（`system/logging/logd/LogStatistics.h`）维护了按 UID、PID、TID 和标签的计数器：

```cpp
// system/logging/logd/LogStatistics.h  (simplified)
class LogStatistics {
    size_t mSizes[LOG_ID_MAX];
    size_t mElements[LOG_ID_MAX];

    // Per-buffer, per-UID size tracking
    typedef LogHashtable<uid_t, UidEntry> uidTable_t;
    uidTable_t uidTable[LOG_ID_MAX];

    // Per-buffer, per-PID tracking for system processes
    typedef LogHashtable<pid_t, PidEntry> pidSystemTable_t;
    pidSystemTable_t pidSystemTable[LOG_ID_MAX];

    // Global pid-to-uid and tid-to-uid maps
    typedef LogHashtable<pid_t, PidEntry> pidTable_t;
    pidTable_t pidTable;
    typedef LogHashtable<pid_t, TidEntry> tidTable_t;
    tidTable_t tidTable;

    // Tag tracking
    typedef LogHashtable<uint32_t, TagEntry> tagTable_t;
    tagTable_t tagTable;
    tagTable_t securityTagTable;
};
```

`PruneList` 类与统计数据协同工作，实现智能修剪：

```mermaid
flowchart TD
    A["Buffer full"] --> B{"High-priority prune rules?"}
    B -- Yes --> C["Remove entries matching high-priority rules first"]
    B -- No --> D{"worst_uid_enabled?"}
    D -- Yes --> E["Find UID consuming most space"]
    E --> F["Remove oldest entries from that UID"]
    D -- No --> G["Remove oldest entries globally"]
    C --> H{"Buffer still full?"}
    F --> H
    G --> H
    H -- Yes --> B
    H -- No --> I["Done"]
```

### 58.2.9 缓冲区大小配置详解

`system/logging/logd/LogSize.cpp` 中的缓冲区大小初始化逻辑揭示了平台相关的行为：

```cpp
// system/logging/logd/LogSize.cpp
size_t GetBufferSizeFromProperties(log_id_t log_id) {
    static const bool isDebuggable =
        android::base::GetBoolProperty("ro.debuggable", false);
    if (isDebuggable) {
        static const bool mayOverride = isAllowedToOverrideBufferSize();
        if (mayOverride) {
            if (auto size = GetBufferSizePropertyOverride(log_id)) {
                return *size;
            }
        }
    } else {
        static const bool isLowRam =
            android::base::GetBoolProperty("ro.config.low_ram", false);
        if (isLowRam) {
            return kLogBufferMinSize;  // 64 KB for low-RAM devices
        }
    }
    return kDefaultLogBufferSize;  // 256 KB
}
```

属性查找遵循优先级链：

```mermaid
flowchart TD
    A["GetBufferSizeFromProperties(log_id)"]
    A --> B{"ro.debuggable == true?"}
    B -- Yes --> C{"Automotive or Desktop?"}
    C -- Yes --> D["Check persist.logd.size.{buffer}"]
    D -- Found --> E["Use custom size"]
    D -- Not found --> F["Check ro.logd.size.{buffer}"]
    F -- Found --> E
    F -- Not found --> G["Check persist.logd.size"]
    G -- Found --> E
    G -- Not found --> H["Check ro.logd.size"]
    H -- Found --> E
    H -- Not found --> I["Use default: 256 KB"]

    C -- No --> I
    B -- No --> J{"ro.config.low_ram == true?"}
    J -- Yes --> K["Use minimum: 64 KB"]
    J -- No --> I
```

该设计解决了源代码中记录的一个实际问题：过大的自定义日志大小与压缩日志结合，可能导致 bugreport 收集期间 logcat 超时（参见注释中引用的 b/196856709）。

### 58.2.10 压缩

logd 通过 `CompressionEngine` 层次结构（`system/logging/logd/CompressionEngine.h`）支持压缩存储：

```cpp
// system/logging/logd/CompressionEngine.h
class CompressionEngine {
  public:
    static CompressionEngine& GetInstance();
    virtual bool Compress(SerializedData& in, size_t data_length,
                          SerializedData& out) = 0;
    virtual bool Decompress(SerializedData& in, SerializedData& out) = 0;
};

class ZstdCompressionEngine : public CompressionEngine { ... };
class ZlibCompressionEngine : public CompressionEngine { ... };
```

Zstd 压缩是现代设备上的默认选项，对于典型的日志流可提供大约 3-5 倍的压缩比，同时增加极少的 CPU 开销。

`LogStatistics` 类独立跟踪压缩和未压缩的大小。`Sizes()` 方法返回压缩大小（实际消耗的内存），而 `SizeReadable()` 返回未压缩大小（用户期望的值）：

```cpp
// system/logging/logd/LogStatistics.h
size_t Sizes(log_id_t id) const {
    auto lock = std::lock_guard{lock_};
    if (overhead_[id]) {
        return *overhead_[id];  // compressed size
    }
    return mSizes[id];
}

size_t SizeReadable(log_id_t id) const {
    auto lock = std::lock_guard{lock_};
    return mSizes[id];  // uncompressed size
}
```

### 58.2.11 审计日志：LogAudit

`LogAudit` 类（`system/logging/logd/LogAudit.h`）处理来自内核审计子系统的 SELinux 审计消息：

```cpp
// system/logging/logd/LogAudit.h
class LogAudit : public SocketListener {
    LogBuffer* logbuf;
    int fdDmesg;
    bool main;     // log to main buffer
    bool events;   // log to events buffer
  public:
    LogAudit(LogBuffer* buf, int fdDmesg);
    int log(char* buf, size_t len);
  private:
    std::string denialParse(const std::string& denial,
                            char terminator,
                            const std::string& search_term);
    std::string auditParse(const std::string& string, uid_t uid);
};
```

LogAudit 解析内核审计消息（SELinux 拒绝、能力检查）并将其路由到适当的日志缓冲区。`denialParse()` 方法从原始拒绝字符串中提取结构化字段，使其可以通过 logcat 搜索。

### 58.2.12 事件日志标签：LogTags

`LogTags` 类（`system/logging/logd/LogTags.h`）管理数值事件标签 ID 与其可读名称/格式之间的映射：

```cpp
// system/logging/logd/LogTags.h
class LogTags {
    android::RWLock rwlock;

    // key is Name + "+" + Format
    std::unordered_map<std::string, uint32_t> key2tag;

    // UID-based access control for tags
    typedef std::unordered_set<uid_t> uid_list;
    std::unordered_map<uint32_t, uid_list> tag2uid;

    std::unordered_map<uint32_t, std::string> tag2name;
    std::unordered_map<uint32_t, std::string> tag2format;

    static const size_t max_per_uid = 256;  // Cap on tags per uid
    std::unordered_map<uid_t, size_t> uid2count;

  public:
    static const char system_event_log_tags[];
    static const char dynamic_event_log_tags[];
    static const char debug_event_log_tags[];

    const char* tagToName(uint32_t tag) const;
    const char* tagToFormat(uint32_t tag) const;
    uint32_t nameToTag(const char* name) const;
};
```

标签来源包括：

- **系统标签**：`/system/etc/event-log-tags`（从源码构建）
- **动态标签**：`/data/misc/logd/event-log-tags`（运行时注册）
- **调试标签**：`/data/misc/logd/debug-event-log-tags`（仅 userdebug/eng 版本）

每个 UID 最多 256 个标签的限制防止了单个应用程序耗尽标签命名空间。

### 58.2.13 日志级别与过滤

Android 定义以下日志级别，按严重性递增顺序排列：

| 级别 | 整数 | 宏 | Java 常量 |
|------|------|-----|-----------|
| Verbose | 2 | `ALOGV` | `Log.VERBOSE` |
| Debug | 3 | `ALOGD` | `Log.DEBUG` |
| Info | 4 | `ALOGI` | `Log.INFO` |
| Warn | 5 | `ALOGW` | `Log.WARN` |
| Error | 6 | `ALOGE` | `Log.ERROR` |
| Fatal | 7 | `ALOGF` (断言) | `Log.ASSERT` |

在发布版本中，`ALOGV` 调用会被完全编译掉（它们展开为 `if (false)` 块），因此发布版本中详细日志没有开销。

**使用 logcat 进行过滤：**

```bash
# Show only error and above from tag "MyApp"
adb logcat MyApp:E *:S

# Show with threadtime format (default)
adb logcat -v threadtime

# Show with color
adb logcat -v color

# Filter by PID
adb logcat --pid=1234

# Filter by UID
adb logcat --uid=10042

# Regular expression filter
adb logcat -e "Exception|Error"

# Show recent N lines then exit
adb logcat -t 100

# Print and exit (don't block)
adb logcat -d
```

### 58.2.14 使用 EventLog 进行结构化日志记录

对于机器可解析的日志记录，Android 提供了 EventLog 系统。事件定义在 `system/logging/logd/event.logtags` 中，并以二进制数据而非文本字符串记录：

```
# Tag number, tag name, format
# Format: (name|type), where type:
#   1: int
#   2: long
#   3: string
#   4: list
42    answer     (to_life|1)
2718  e          (euler|1|5)
2747  contacts   (contact_count|1|1),(lookup_count|1|1)
```

结构化日志的优势：

- 更小的线缆大小（没有字符串格式化开销）
- 无需正则表达式即可被机器解析
- 在 logcat 统计中进行基于标签的聚合
- 与指标收集集成

### 58.2.15 权限与安全性

日志访问在多个层级进行控制：

1. **写入端**：任何进程都可以写入 main 和 system 缓冲区。写入 security 缓冲区需要 `LOG_ID_SECURITY` 权限，在 `clientCanWriteSecurityLog()` 中检查。

2. **读取端**：`system/logging/logd/LogPermissions.h` 中的函数 `clientHasLogCredentials()` 检查连接的客户端是否被授权：

```cpp
// system/logging/logd/LogPermissions.h
bool clientHasLogCredentials(uid_t uid, gid_t gid, pid_t pid);
bool clientHasLogCredentials(SocketClient* cli);
bool clientCanWriteSecurityLog(uid_t uid, gid_t gid, pid_t pid);
bool clientIsExemptedFromUserConsent(SocketClient* cli);
```

3. **Binder 批准**：`LogdNativeService` 提供了一个 Binder 接口用于对挂起的读取器线程做出批准/拒绝决策，允许系统通过 AppOps 对日志访问进行门控：

```cpp
// system/logging/logd/LogdNativeService.cpp
android::binder::Status LogdNativeService::approve(
    int32_t uid, int32_t gid, int32_t pid, int32_t fd) {
    reader_list_->HandlePendingThread(uid, gid, pid, fd, true);
    return android::binder::Status::ok();
}
```

### 58.2.16 Logcat 命令参考

| 命令 | 描述 |
|------|------|
| `logcat` | 流式输出所有日志缓冲区 |
| `logcat -b <缓冲区>` | 选择缓冲区（main、system、radio、events、crash） |
| `logcat -c` | 清空所选缓冲区 |
| `logcat -g` | 显示缓冲区大小 |
| `logcat -G <大小>` | 设置缓冲区大小（例如 `16M`） |
| `logcat -S` | 显示按 UID/PID 的统计 |
| `logcat -p` | 显示修剪规则 |
| `logcat -P '<规则>'` | 设置修剪规则 |
| `logcat -v <格式>` | 设置输出格式（brief、process、tag、thread、threadtime、time、color、epoch、monotonic、uid、long、raw） |
| `logcat -d` | 转储并退出（非阻塞） |
| `logcat -t <行数>` | 显示最近 N 行并退出 |
| `logcat -T '<时间>'` | 显示自时间戳以来的行 |
| `logcat --pid=<pid>` | 按进程 ID 过滤 |
| `logcat --uid=<uid>` | 按用户 ID 过滤 |
| `logcat -e '<正则>'` | 按正则表达式过滤 |
| `logcat -f <文件>` | 将日志写入文件 |
| `logcat -r <千字节>` | 每 N KB 轮转日志 |
| `logcat -n <数量>` | 保留的轮转日志数量 |
| `logcat --wrap` | 包装时休眠并打印 |

---
## 58.3 Perfetto：系统级追踪

### 58.3.1 架构

Perfetto 是 Android 的系统级追踪框架，取代了传统的 `systrace` 工具。其架构遵循生产者-消费者模型，多个数据源将追踪数据包写入集中式追踪服务。

```mermaid
graph TB
    subgraph "Trace Consumers"
        CMDLINE["perfetto CLI"]
        SDK["Tracing SDK<br/>(in-process)"]
        UI["Perfetto UI"]
    end

    subgraph "Tracing Service (traced)"
        SVC["TracingServiceImpl"]
        SMB["Shared Memory Buffers"]
        CFG["TraceConfig"]
    end

    subgraph "Data Sources / Producers"
        subgraph "traced_probes"
            FT["FtraceDataSource"]
            PS["ProcessStatsDataSource"]
            SYS["SysStatsDataSource"]
            PKG["PackagesListDataSource"]
        end
        subgraph "Framework Producers"
            SF_P["SurfaceFlinger"]
            ART_P["ART Runtime"]
            HWUI_P["HWUI (RenderThread)"]
        end
        subgraph "Kernel"
            FTRACE_K["ftrace ring buffer"]
            PERF_K["perf_event_open"]
        end
    end

    CMDLINE --> SVC
    SDK --> SVC
    UI --> SVC

    SVC <--> SMB

    FT --> SMB
    PS --> SMB
    SYS --> SMB
    PKG --> SMB
    SF_P --> SMB
    ART_P --> SMB
    HWUI_P --> SMB

    FT --> FTRACE_K
```

源代码位于 `external/perfetto/`，结构如下：

| 目录 | 内容 |
|-----------|----------|
| `src/traced/` | 追踪守护进程（`traced`） |
| `src/traced/service/` | 核心服务实现 |
| `src/traced/probes/` | 内置数据源生产者 |
| `src/tracing/` | 追踪 SDK 和客户端库 |
| `src/trace_processor/` | 基于 SQL 的追踪分析引擎 |
| `src/perfetto_cmd/` | `perfetto` 命令行工具 |
| `src/profiling/` | heapprofd 和性能剖析 |
| `protos/perfetto/trace/` | 追踪数据包的 Protobuf 定义 |
| `include/perfetto/tracing/` | 公开的 C++ 追踪 API |

### 58.3.2 追踪服务：traced

追踪服务（`traced`）是中央协调器。它：

1. 接受来自生产者（数据源）和消费者（追踪会话）的连接。

2. 管理生产者和服务之间的共享内存缓冲区。
3. 应用 `TraceConfig` 来选择要启用的数据源。
4. 处理追踪输出（文件、流式或内存中）。

该服务作为持久化守护进程运行，由 init 启动：

```
# external/perfetto/perfetto.rc (simplified)
service traced /system/bin/traced
    class late_start
    disabled
    user nobody
    group nobody
    writepid /dev/cpuset/system-background/tasks
```

### 58.3.3 数据源

Perfetto 的强大之处在于其可扩展的数据源模型。每个数据源都是一个插件，以 protobuf 格式生成追踪数据包。

**内置数据源**（来自 `traced_probes`）：

| 数据源 | 类别 | 捕获内容 |
|-------------|----------|-----------------|
| `linux.ftrace` | 内核 | 调度、I/O、内存、自定义追踪点 |
| `linux.process_stats` | 进程 | 基于 /proc 的进程/线程统计信息 |
| `linux.sys_stats` | 系统 | /proc/stat、/proc/meminfo、/proc/vmstat |
| `linux.system_info` | 系统 | CPU 信息、内核版本 |
| `android.packages_list` | Android | 已安装应用包映射 |
| `android.log` | Android | Logcat 集成 |
| `android.gpu.memory` | GPU | GPU 内存追踪 |

**框架数据源**（atrace 集成）：

| 类别标签 | 框架组件 |
|-------------|-------------------|
| `gfx` | SurfaceFlinger、HWUI |
| `view` | 视图系统 |
| `wm` | WindowManager |
| `am` | ActivityManager |
| `audio` | AudioFlinger |
| `video` | MediaCodec |
| `camera` | CameraService |
| `input` | InputDispatcher |
| `res` | 资源加载 |
| `dalvik` | ART 虚拟机 |
| `binder_driver` | Binder 内核驱动 |
| `sched` | CPU 调度器 |
| `freq` | CPU 频率 |
| `idle` | CPU 空闲状态 |
| `disk` | 磁盘 I/O |

### 58.3.4 追踪配置

Perfetto 追踪会话通过 `TraceConfig` protobuf 进行配置。以下是用于调试帧丢失的代表性配置：

```protobuf
# jank_trace.pbtxt
buffers {
    size_kb: 131072
    fill_policy: RING_BUFFER
}
data_sources {
    config {
        name: "linux.ftrace"
        ftrace_config {
            ftrace_events: "sched/sched_switch"
            ftrace_events: "sched/sched_waking"
            ftrace_events: "power/cpu_frequency"
            ftrace_events: "power/cpu_idle"
            ftrace_events: "power/suspend_resume"
            atrace_categories: "gfx"
            atrace_categories: "view"
            atrace_categories: "wm"
            atrace_categories: "am"
            atrace_categories: "input"
            atrace_apps: "*"
        }
    }
}
data_sources {
    config {
        name: "linux.process_stats"
        process_stats_config {
            scan_all_processes_on_start: true
            proc_stats_poll_ms: 1000
        }
    }
}
duration_ms: 10000
```

运行追踪：

```bash
# Record a 10-second trace
adb shell perfetto -c /data/local/tmp/jank_trace.pbtxt \
    -o /data/misc/perfetto-traces/trace.perfetto-trace

# Pull the trace
adb pull /data/misc/perfetto-traces/trace.perfetto-trace .
```

### 58.3.5 atrace 集成

Perfetto 通过 ftrace 数据源与传统的 `atrace` 系统集成。当配置中指定了 `atrace_categories` 时，`traced_probes` 会启用相应的 atrace 类别，进而启用框架代码中的 `ATRACE_BEGIN()`/`ATRACE_END()` 标记。

流程如下：

```mermaid
sequenceDiagram
    participant Perfetto as perfetto CLI
    participant Traced as traced
    participant Probes as traced_probes
    participant Atrace as atrace
    participant Ftrace as /sys/kernel/tracing

    Perfetto->>Traced: StartTracing(config)
    Traced->>Probes: SetupDataSource("linux.ftrace")
    Probes->>Atrace: Enable categories (gfx, view, ...)
    Atrace->>Ftrace: Set trace_marker enable
    Atrace-->>Probes: Categories enabled

    Note over Ftrace: Framework code writes ATRACE_BEGIN/END markers

    Probes->>Ftrace: Read ftrace ring buffer
    Probes->>Traced: Write trace packets to SMB

    Perfetto->>Traced: StopTracing
    Traced->>Probes: TeardownDataSource
    Probes->>Atrace: Disable categories
```

### 58.3.6 追踪处理器和 SQL 查询

Perfetto 的 `trace_processor` 是一个强大的分析引擎，它导入追踪文件并将其暴露为 SQL 数据库。它位于 `external/perfetto/src/trace_processor/`。

关键表与视图：

| 表/视图 | 内容 |
|------------|----------|
| `slice` | 所有追踪事件（开始/结束对） |
| `thread_slice` | 与线程关联的片断 |
| `process` | 进程元数据（pid、名称、uid） |
| `thread` | 线程元数据（tid、名称、进程） |
| `sched_slice` | CPU 调度事件 |
| `counter` | 计数器值（CPU 频率、内存等） |
| `android_logs` | Logcat 条目 |
| `ftrace_event` | 原始 ftrace 事件 |
| `args` | 片断上的键值参数 |
| `metadata` | 追踪级元数据 |

**示例 SQL 查询：**

```sql
-- Find the longest main-thread slices (potential jank sources)
SELECT
    ts,
    dur / 1e6 as dur_ms,
    name
FROM slice
WHERE track_id IN (
    SELECT id FROM thread_track
    WHERE utid IN (
        SELECT utid FROM thread
        WHERE is_main_thread = 1
    )
)
ORDER BY dur DESC
LIMIT 20;

-- CPU frequency distribution during the trace
SELECT
    cpu,
    CAST(value AS INT) as freq_khz,
    COUNT(*) as sample_count,
    SUM(dur) / 1e9 as total_seconds
FROM counter
JOIN counter_track ON counter.track_id = counter_track.id
WHERE counter_track.name = 'cpufreq'
GROUP BY cpu, freq_khz
ORDER BY cpu, freq_khz;

-- Scheduling latency for a specific process
SELECT
    thread.name,
    AVG(sched_slice.dur) / 1e6 as avg_runtime_ms,
    MAX(sched_slice.dur) / 1e6 as max_runtime_ms,
    COUNT(*) as schedule_count
FROM sched_slice
JOIN thread USING (utid)
JOIN process USING (upid)
WHERE process.name LIKE '%myapp%'
GROUP BY thread.name
ORDER BY avg_runtime_ms DESC;

-- Binder transaction latency
SELECT
    client_ts,
    client_dur / 1e6 as dur_ms,
    client_process,
    server_process
FROM android_binder_txns
WHERE client_dur > 16e6  -- longer than one frame
ORDER BY client_dur DESC
LIMIT 20;
```

交互式使用 `trace_processor_shell`：

```bash
# Launch interactive SQL shell
trace_processor_shell trace.perfetto-trace

# Run a query file
trace_processor_shell --query-file=analysis.sql trace.perfetto-trace
```

### 58.3.7 Perfetto UI

Perfetto UI（位于 `ui.perfetto.dev`）提供基于 Web 的可视化：

```mermaid
graph LR
    subgraph "Browser"
        UI["Perfetto UI"]
        WASM["TraceProcessor<br/>(WASM)"]
        VIZ["Timeline Visualization"]
        SQL["SQL Console"]
    end

    subgraph "Input"
        FILE["Trace file"]
        ADB["adb WebUSB"]
        URL["URL"]
    end

    FILE --> UI
    ADB --> UI
    URL --> UI

    UI --> WASM
    WASM --> VIZ
    WASM --> SQL
```

关键 UI 功能：

- **时间线视图**：按进程和线程组织，可滚动/缩放查看追踪事件。

- **SQL 控制台**：对追踪执行即席查询。
- **指标**：用于常见分析（启动时间、卡顿、内存等）的预构建指标查询。

- **火焰图**：用于 CPU 分析和堆分析数据。
- **流程事件**：可视化因果关系（例如 binder 请求->响应）。

### 58.3.8 Perfetto 追踪格式

Perfetto 追踪使用基于 protobuf 的格式，定义在 `external/perfetto/protos/perfetto/trace/trace.proto` 中。追踪是一系列 `TracePacket` 消息：

```mermaid
graph TD
    subgraph "Trace File Structure"
        TRACE["Trace (repeated TracePacket)"]
        TP1["TracePacket #1<br/>(clock snapshot)"]
        TP2["TracePacket #2<br/>(process_tree)"]
        TP3["TracePacket #3<br/>(ftrace_events)"]
        TP4["TracePacket #4<br/>(track_event)"]
        TPN["TracePacket #N<br/>(...)"]
    end

    TRACE --> TP1
    TRACE --> TP2
    TRACE --> TP3
    TRACE --> TP4
    TRACE --> TPN
```

追踪格式中的关键 protobuf 类型：

| Proto 文件 | 内容 |
|------------|----------|
| `trace.proto` | 顶级 Trace 消息 |
| `trace_packet.proto` | TracePacket，包含所有可能的数据源负载 |
| `ftrace/ftrace_event_bundle.proto` | Ftrace 事件数据 |
| `track_event/track_event.proto` | 用户空间追踪事件 |
| `ps/process_tree.proto` | 进程/线程元数据 |
| `clock_snapshot.proto` | 时钟同步数据 |
| `profiling/profile_packet.proto` | CPU/堆分析数据 |
| `android/packages_list.proto` | Android 包元数据 |
| `power/battery_counters.proto` | 电池计数器数据 |

追踪处理器导入所有这些数据包类型，并从中构建关系数据库，随后可通过 SQL 进行查询。

### 58.3.9 Perfetto 指标

Perfetto 附带预构建指标，无需编写 SQL 即可对追踪进行计算：

```bash
# List available metrics
trace_processor_shell --list-metrics trace.perfetto-trace

# Compute a specific metric
trace_processor_shell --run-metrics android_startup \
    trace.perfetto-trace

# Compute all Android metrics
trace_processor_shell --run-metrics android_mem,android_startup,\
android_binder,android_blocking_calls trace.perfetto-trace
```

可用的 Android 专用指标：

| 指标 | 描述 |
|--------|-------------|
| `android_startup` | 应用冷/温/热启动时间分解 |
| `android_binder` | Binder 事务延迟统计信息 |
| `android_mem` | 随时间推移的内存使用情况 |
| `android_blocking_calls` | 阻塞主线程的调用 |
| `android_camera` | 相机管线延迟 |
| `android_cpu` | CPU 使用率和调度指标 |
| `android_gpu` | GPU 利用率指标 |
| `android_jank` | 帧卡顿检测与分类 |
| `android_lmk` | 低内存杀手事件 |
| `android_ion` | ION/DMA-BUF 内存分配 |

### 58.3.10 常用 Perfetto 方式

**从命令行记录系统追踪：**

```bash
# Quick 10-second trace with common categories
adb shell perfetto -o /data/misc/perfetto-traces/trace \
    -t 10s \
    sched freq idle am wm gfx view input

# Record with custom config file
adb shell perfetto -c - --txt < config.pbtxt \
    -o /data/misc/perfetto-traces/trace
```

**使用环形缓冲区将长追踪记录到文件：**

```bash
adb shell perfetto \
    --txt \
    -c - \
    -o /data/misc/perfetto-traces/trace <<EOF
buffers { size_kb: 262144  fill_policy: RING_BUFFER }
data_sources {
    config {
        name: "linux.ftrace"
        ftrace_config {
            ftrace_events: "sched/sched_switch"
            atrace_categories: "gfx"
            atrace_categories: "view"
        }
    }
}
duration_ms: 60000
EOF
```

**记录应用启动：**

```bash
# Start trace, launch app, stop trace
adb shell perfetto --background \
    -o /data/misc/perfetto-traces/startup_trace \
    -t 15s sched freq am wm gfx view dalvik

adb shell am start -W com.example.myapp/.MainActivity
sleep 15
adb pull /data/misc/perfetto-traces/startup_trace .
```

---
## 58.4 simpleperf：CPU 性能分析

### 58.4.1 架构

simpleperf 是 Android 原生的 CPU 分析器，构建在 Linux 的 `perf_events` 子系统之上。其源代码位于 `system/extras/simpleperf/`。

```mermaid
graph TB
    subgraph "simpleperf Architecture"
        subgraph "Record Phase (on device)"
            CMD_RECORD["cmd_record.cpp"]
            EVT_SEL["EventSelectionSet"]
            EVT_FD["EventFd<br/>(perf_event_open)"]
            MMAP["mmap'd ring buffer"]
            UNWINDER["OfflineUnwinder"]
            REC_FILE["perf.data file"]
        end

        subgraph "Report Phase (host or device)"
            CMD_REPORT["cmd_report.cpp"]
            CMD_STAT["cmd_stat.cpp"]
            DSO["DSO symbol resolution"]
            CALLCHAIN["CallChainJoiner"]
            FLAME["FlameGraph generation"]
        end

        subgraph "Kernel"
            PE["perf_event subsystem"]
            PMU["PMU counters"]
            SW_EVT["Software events"]
            TP_EVT["Tracepoint events"]
        end
    end

    CMD_RECORD --> EVT_SEL
    EVT_SEL --> EVT_FD
    EVT_FD --> PE
    PE --> PMU
    PE --> SW_EVT
    PE --> TP_EVT
    EVT_FD --> MMAP
    MMAP --> UNWINDER
    UNWINDER --> REC_FILE

    REC_FILE --> CMD_REPORT
    REC_FILE --> CMD_STAT
    CMD_REPORT --> DSO
    CMD_REPORT --> CALLCHAIN
    CALLCHAIN --> FLAME
```

### 58.4.2 命令框架

simpleperf 使用在 `system/extras/simpleperf/command.h` 中定义的模块化命令框架：

```cpp
// system/extras/simpleperf/command.h
class Command {
 public:
  Command(const std::string& name, const std::string& short_help_string,
          const std::string& long_help_string);
  virtual bool Run(const std::vector<std::string>&) { return false; }
  // ...
};

// Registered commands:
void RegisterRecordCommand();
void RegisterReportCommand();
void RegisterStatCommand();
void RegisterListCommand();
void RegisterKmemCommand();
void RegisterTraceSchedCommand();
void RegisterMonitorCommand();
// ... and more
```

主要命令：

| 命令 | 源文件 | 用途 |
|---------|--------|---------|
| `record` | `cmd_record.cpp` | 收集性能分析样本 |
| `report` | `cmd_report.cpp` | 分析记录的数据 |
| `stat` | `cmd_stat.cpp` | 统计硬件事件 |
| `list` | `cmd_list.cpp` | 列出可用事件 |
| `dumprecord` | `cmd_dumprecord.cpp` | 转储原始记录内容 |
| `inject` | `cmd_inject.cpp` | 处理 ETM 数据 |
| `kmem` | `cmd_kmem.cpp` | 内核内存性能分析 |
| `trace-sched` | `cmd_trace_sched.cpp` | 调度跟踪分析 |
| `monitor` | `cmd_monitor.cpp` | 实时事件监控 |

### 58.4.3 EventFd：perf_event 接口

`EventFd` 类（`system/extras/simpleperf/event_fd.h`）封装了内核的 `perf_event_open()` 系统调用：

```cpp
// system/extras/simpleperf/event_fd.h
class EventFd {
 public:
  static std::unique_ptr<EventFd> OpenEventFile(
      const perf_event_attr& attr, pid_t tid, int cpu,
      EventFd* group_event_fd, const std::string& event_name,
      bool report_error = true);

  bool SetEnableEvent(bool enable);
  bool ReadCounter(PerfCounter* counter);
  bool CreateMappedBuffer(size_t mmap_pages, bool report_error);
  std::vector<char> GetAvailableMmapData();
  bool CreateAuxBuffer(size_t aux_buffer_size, bool report_error);
  bool StartPolling(IOEventLoop& loop,
                    const std::function<bool()>& callback);

 protected:
  const perf_event_attr attr_;
  int perf_event_fd_;
  volatile perf_event_mmap_page* mmap_metadata_page_;
  char* mmap_data_buffer_;
  size_t mmap_data_buffer_size_;
};
```

`PerfCounter` 结构体捕获计数器值，包含 `time-enabled` 和 `time-running` 字段以支持多路复用：

```cpp
struct PerfCounter {
  uint64_t value;         // The event count
  uint64_t time_enabled;  // Time the counter was enabled
  uint64_t time_running;  // Time the counter was actually running
  uint64_t id;            // Counter ID for group identification
};
```

### 58.4.4 录制 CPU 性能分析

**基本 CPU 性能分析：**

```bash
# Profile a running process
adb shell simpleperf record -p <pid> --duration 10 -o /data/local/tmp/perf.data

# Profile a command
adb shell simpleperf record -o /data/local/tmp/perf.data -- ls /

# Profile with dwarf-based call graphs
adb shell simpleperf record -p <pid> --call-graph dwarf \
    --duration 10 -o /data/local/tmp/perf.data

# Profile with frame-pointer call graphs (faster, less accurate)
adb shell simpleperf record -p <pid> --call-graph fp \
    --duration 10 -o /data/local/tmp/perf.data

# Profile system-wide (requires root)
adb shell simpleperf record -a --duration 10 -o /data/local/tmp/perf.data
```

**分析特定应用：**

```bash
# Profile a debuggable/profileable app
adb shell simpleperf record --app com.example.myapp \
    --call-graph dwarf --duration 10 \
    -o /data/local/tmp/perf.data
```

### 58.4.5 分析结果

**基于文本的报告：**

```bash
# Pull the data
adb pull /data/local/tmp/perf.data .

# Basic report
simpleperf report -i perf.data

# Sort by different criteria
simpleperf report -i perf.data --sort comm,pid,tid,dso,symbol

# Show call graph
simpleperf report -i perf.data -g

# Filter by DSO
simpleperf report -i perf.data --dsos /system/lib64/libc.so
```

**示例报告输出：**

```
Overhead  Shared Object            Symbol
62.23%    libmyapp.so              MyApp::processFrame()
 15.42%   libc.so                  memcpy
  8.17%   libart.so                art::gc::Heap::ConcurrentCopying
  5.33%   libhwui.so               android::uirenderer::RenderNode::pr...
  3.89%   [kernel.kallsyms]        copy_page
  2.11%   libutils.so              android::RefBase::incStrong
  ...
```

### 58.4.6 火焰图

simpleperf 包含用于生成火焰图的脚本：

```bash
# Generate flame graph HTML
python simpleperf/scripts/report_html.py -i perf.data -o report.html

# Generate Brendan Gregg-style flame graph
# (the inferno entry point is the inferno.sh / inferno.bat wrapper, which
#  invokes system/extras/simpleperf/scripts/inferno/inferno.py)
simpleperf/scripts/inferno.sh -i perf.data -o flame.html

# Generate FlameGraph-compatible folded stacks
simpleperf report -i perf.data -g --print-callgraph > stacks.txt
```

```mermaid
graph TB
    subgraph "Flame Graph Reading Guide"
        direction TB
        A["Width = % of total samples"]
        B["Vertical = call depth (caller below, callee above)"]
        C["Color = arbitrary (no special meaning)"]
        D["Horizontal order = alphabetical (not temporal)"]
    end

    subgraph "Example Stack"
        MAIN["main() ---- 100%"]
        PROC["processFrame() ---- 60%"]
        RENDER["renderScene() ---- 35%"]
        MEMCPY["memcpy() ---- 15%"]
        GC["GC::collect() ---- 8%"]
    end

    MAIN --> PROC
    MAIN --> GC
    PROC --> RENDER
    PROC --> MEMCPY
```

### 58.4.7 硬件性能计数器

simpleperf 可以统计特定的硬件事件：

```bash
# Count cache misses
adb shell simpleperf stat -e cache-misses,cache-references \
    -p <pid> --duration 5

# Count branch mispredictions
adb shell simpleperf stat \
    -e branch-misses,branch-instructions \
    -p <pid> --duration 5

# Count instructions per cycle (IPC)
adb shell simpleperf stat \
    -e instructions,cpu-cycles \
    -p <pid> --duration 5

# List all available events
adb shell simpleperf list
```

**示例 stat 输出：**

```
Performance counter statistics:

    523,847,293  cpu-cycles          # 1.523 GHz
    312,567,891  instructions        # 0.60 insn per cycle
     12,345,678  cache-references
      1,234,567  cache-misses        # 10.00% of all cache refs
         56,789  branch-misses       # 0.18% of all branches

       0.344123  seconds time elapsed
```

### 58.4.8 ETM（嵌入式跟踪宏单元）支持

simpleperf 支持 ARM 的 ETM 以实现指令级跟踪，通过 `ETMDecoder.h`、`ETMRecorder.h` 和 `ETMConstants.h` 等文件暴露：

```bash
# Record ETM trace
adb shell simpleperf record -e cs-etm --duration 1 \
    -p <pid> -o /data/local/tmp/etm.data

# Inject and process ETM data
simpleperf inject -i etm.data -o etm_processed.data

# Analyze branch coverage
simpleperf inject -i etm.data --output branch-list \
    -o branch_list.txt
```

### 58.4.9 simpleperf 脚本

simpleperf 在 `system/extras/simpleperf/scripts/` 中包含一套丰富的 Python 脚本，用于常见工作流：

| 脚本 | 用途 |
|--------|---------|
| `app_profiler.py` | 带符号解析的自动应用性能分析 |
| `report_html.py` | 生成带火焰图的交互式 HTML 报告 |
| `inferno.sh` / `inferno/inferno.py` | 生成独立的火焰图 HTML |
| `report_sample.py` | 将 perf.data 转换为协议缓冲区格式 |
| `annotate.py` | 热点函数的源代码级注释 |
| `pprof_proto_generator.py` | 生成适用于 Go 生态系统的 pprof 格式 |
| `simpleperf_report_lib.py` | 用于自定义分析脚本的 Python 库 |
| `binary_cache_builder.py` | 构建用于符号化的二进制缓存 |
| `debug_unwind_reporter.py` | 调试展开问题 |

使用 `app_profiler.py` 的示例工作流：

```bash
# This script handles the entire record-pull-symbolize workflow
python3 app_profiler.py \
    -p com.example.myapp \
    -r "-g --duration 10" \
    -lib path/to/app/native/libs/

# Then generate an HTML report
python3 report_html.py -i perf.data -o report.html
```

### 58.4.10 调用图方法对比

simpleperf 支持多种捕获调用栈的方法：

```mermaid
graph TD
    subgraph "DWARF-based (--call-graph dwarf)"
        D1["Most accurate"]
        D2["Works with all compilers"]
        D3["Higher overhead (stack copy)"]
        D4["Larger perf.data files"]
    end

    subgraph "Frame Pointer (--call-graph fp)"
        F1["Lower overhead"]
        F2["Requires -fno-omit-frame-pointer"]
        F3["Not always available in release builds"]
        F4["Smaller perf.data files"]
    end

    subgraph "LBR (Last Branch Record)"
        L1["Hardware-based"]
        L2["Very low overhead"]
        L3["Limited depth (~8-32 entries)"]
        L4["Not available on all CPUs"]
    end
```

| 方法 | 标志 | 准确性 | 开销 | 栈深度 |
|--------|------|----------|----------|-------------|
| DWARF | `--call-graph dwarf` | 优秀 | 中-高 | 无限制 |
| 帧指针（Frame Pointer） | `--call-graph fp` | 良好 | 低 | 无限制（如果 FP 已设置） |
| LBR | （在支持的硬件上自动启用） | 良好 | 极低 | 8-32 项 |
| 无 | （默认） | 仅平坦 | 最小 | 0 |

### 58.4.11 JIT 调试支持

simpleperf 通过 `JITDebugReader` 类（`system/extras/simpleperf/JITDebugReader.h`）处理 JIT 编译代码（来自 ART），该类从 ART 运行时读取 JIT 调试描述符，以解析 JIT 编译方法中的符号。

```mermaid
sequenceDiagram
    participant SP as simpleperf
    participant ART as ART Runtime
    participant Kernel as Kernel

    SP->>Kernel: perf_event_open()
    Kernel-->>SP: fd

    Note over ART: JIT compiles method M

    ART->>ART: Update jit_debug_descriptor
    SP->>ART: Read /proc/<pid>/mem<br/>(JIT debug descriptor)
    SP->>SP: Map JIT code range to<br/>method name + offset

    Kernel->>SP: Sample event (IP in JIT region)
    SP->>SP: Resolve to "com.example.App.method()"
```

---
## 58.5 heapprofd：通过 Perfetto 进行堆分析

### 58.5.1 架构

heapprofd 是一个原生堆分析器，与 Perfetto 集成用于收集和可视化。其源代码位于 `external/perfetto/src/profiling/memory/`。

```mermaid
graph TB
    subgraph "Target Process"
        MALLOC["malloc() / free()"]
        INTERCEPT["heapprofd client<br/>(LD_PRELOAD or signal)"]
        SHM["Shared memory<br/>ring buffer"]
    end

    subgraph "heapprofd Daemon"
        PRODUCER["HeapprofdProducer"]
        BOOKKEEP["Bookkeeping<br/>(call stacks, sizes)"]
        UNWINDER_H["Stack unwinding"]
    end

    subgraph "Perfetto"
        TRACED_H["traced"]
        OUTPUT["Trace file (.perfetto-trace)"]
    end

    subgraph "Analysis"
        TP_H["trace_processor"]
        FLAMEGRAPH["Heap flamegraph"]
    end

    MALLOC --> INTERCEPT
    INTERCEPT --> SHM
    SHM --> PRODUCER
    PRODUCER --> BOOKKEEP
    PRODUCER --> UNWINDER_H
    PRODUCER --> TRACED_H
    TRACED_H --> OUTPUT
    OUTPUT --> TP_H
    TP_H --> FLAMEGRAPH
```

### 58.5.2 关键源文件

| 文件 | 用途 |
|------|---------|
| `heapprofd.cc` | 守护进程入口 |
| `heapprofd_producer.cc` | Perfetto 生产者集成 |
| `client.cc` | 进程内客户端库 |
| `client_api.cc` | 自定义分配器的公共 API |
| `bookkeeping.cc` | 调用堆栈去重和大小追踪 |
| `bookkeeping_dump.cc` | 分析数据的序列化 |

### 58.5.3 工作原理

1. **拦截（Interception）**：heapprofd 通过 `LD_PRELOAD`（适用于可调试应用）或基于信号的机制（在运行时修补 malloc 调度表）来拦截 `malloc`/`free` 调用。

2. **采样（Sampling）**：并非每次分配都会被记录。heapprofd 使用泊松采样：每次分配都有与其大小成比例的概率被采样。采样间隔是可配置的（默认：4096 字节）。

3. **栈展开（Stack unwinding）**：当采样到一次分配时，客户端捕获调用栈（使用帧指针或 DWARF），并通过共享内存发送给守护进程。

4. **记账（Bookkeeping）**：守护进程对调用栈进行去重，并跟踪累积分配大小，生成紧凑的表示形式。

5. **输出（Output）**：分析数据流入 Perfetto 的跟踪格式，可在 Perfetto UI 中以火焰图形式查看。

### 58.5.4 使用 heapprofd

**通过 Perfetto 配置：**

```protobuf
# heap_profile.pbtxt
buffers { size_kb: 131072 }
data_sources {
    config {
        name: "android.heapprofd"
        heapprofd_config {
            sampling_interval_bytes: 4096
            process_cmdline: "com.example.myapp"
            continuous_dump_config {
                dump_phase_ms: 0
                dump_interval_ms: 5000
            }
            shmem_size_bytes: 8388608
            block_client: true
        }
    }
}
duration_ms: 30000
```

```bash
# Record heap profile
adb shell perfetto -c /data/local/tmp/heap_profile.pbtxt \
    -o /data/misc/perfetto-traces/heap.perfetto-trace

# Or use the convenience script
python3 external/perfetto/tools/heap_profile \
    -n com.example.myapp \
    -d 30 \
    --sampling-interval 4096
```

**通过 Android Studio**：Android Studio 中的内存分析器可以触发原生堆转储，底层使用 heapprofd。

### 58.5.5 使用 trace_processor 进行分析

```sql
-- Find the largest allocation call stacks
SELECT
    SUM(size) as total_bytes,
    COUNT(*) as alloc_count,
    GROUP_CONCAT(frame_name, ' <- ') as callstack
FROM heap_profile_allocation
JOIN stack_profile_frame ON frame_id = stack_profile_frame.id
GROUP BY callstack_id
ORDER BY total_bytes DESC
LIMIT 20;

-- Track allocations over time
SELECT
    ts / 1e9 as time_s,
    SUM(size) as cumulative_bytes
FROM heap_profile_allocation
WHERE size > 0
GROUP BY CAST(ts / 1e9 AS INT)
ORDER BY time_s;
```

### 58.5.6 Java 堆分析

对于 Java 堆分析，请使用 `am dumpheap`：

```bash
# Dump Java heap for analysis
adb shell am dumpheap <pid> /data/local/tmp/heap.hprof

# Pull and analyze with Android Studio or MAT
adb pull /data/local/tmp/heap.hprof .
```

Java 堆转储捕获：

- 所有存活对象及其字段
- GC 根和引用链
- 类元数据和实例计数
- 保留大小计算

---
## 58.6 dumpsys：服务检查

### 58.6.1 架构

`dumpsys` 是 Android 的通用服务诊断工具。它连接到每个已注册的 Binder 服务并调用其 `dump()` 方法。

实现位于 `frameworks/native/cmds/dumpsys/`：

```mermaid
graph TB
    subgraph "dumpsys (frameworks/native/cmds/dumpsys/)"
        MAIN_DS["main.cpp"]
        DUMPSYS_CLASS["Dumpsys class<br/>(dumpsys.h / dumpsys.cpp)"]
    end

    subgraph "Binder Infrastructure"
        SM["ServiceManager"]
        BINDER["Binder IPC"]
        PRIO["PriorityDumper"]
    end

    subgraph "System Services"
        AMS_D["ActivityManagerService"]
        WMS_D["WindowManagerService"]
        PM_D["PackageManagerService"]
        SF_D["SurfaceFlinger"]
        BT_D["BluetoothService"]
        NET_D["ConnectivityService"]
        BAT_D["BatteryStatsService"]
        OTHER["... 100+ more services"]
    end

    MAIN_DS --> DUMPSYS_CLASS
    DUMPSYS_CLASS --> SM
    SM --> BINDER
    BINDER --> AMS_D
    BINDER --> WMS_D
    BINDER --> PM_D
    BINDER --> SF_D
    BINDER --> BT_D
    BINDER --> NET_D
    BINDER --> BAT_D
    BINDER --> OTHER
```

### 58.6.2 Dumpsys 类

`Dumpsys` 类（`frameworks/native/cmds/dumpsys/dumpsys.h`）负责协调服务枚举和转储收集：

```cpp
// frameworks/native/cmds/dumpsys/dumpsys.h
class Dumpsys {
  public:
    explicit Dumpsys(android::IServiceManager* sm) : sm_(sm) {}

    int main(int argc, char* const argv[]);

    Vector<String16> listServices(int priorityFlags,
                                   bool supportsProto) const;

    static void setServiceArgs(Vector<String16>& args, bool asProto,
                               int priorityFlags);

    enum Type {
        TYPE_DUMP = 0x1,
        TYPE_PID = 0x2,
        TYPE_STABILITY = 0x4,
        TYPE_THREAD = 0x8,
        TYPE_CLIENTS = 0x10,
    };

    status_t startDumpThread(int dumpTypeFlags,
                              const String16& serviceName,
                              const Vector<String16>& args);
    status_t writeDump(int fd, const String16& serviceName,
                       std::chrono::milliseconds timeout,
                       bool asProto, ...);
    void stopDumpThread(bool dumpComplete);
};
```

### 58.6.3 转储执行流程

当你运行 `dumpsys <service>` 时，会发生以下序列：

```mermaid
sequenceDiagram
    participant User as adb shell
    participant DS as dumpsys
    participant SM as ServiceManager
    participant SVC as Target Service

    User->>DS: dumpsys activity
    DS->>SM: checkService("activity")
    SM-->>DS: IBinder reference

    DS->>DS: pipe() for output redirect
    DS->>DS: Start dump thread

    Note over DS: Dump thread runs in parallel with timeout monitoring

    DS->>SVC: service->dump(fd, args)

    alt Dump completes
        SVC-->>DS: dump output via fd
        DS->>DS: poll() reads data
        DS-->>User: Output to stdout
    else Timeout (default 10s)
        DS-->>User: "DUMP TIMEOUT EXPIRED"
        DS->>DS: Detach thread
    end
```

基于线程的执行并带超时保护至关重要——挂起的服务不能阻塞整个 dumpsys 进程。默认超时时间为 10 秒，可通过 `-t` 选项配置：

```cpp
// frameworks/native/cmds/dumpsys/dumpsys.cpp
int timeoutArgMs = 10000;  // default 10 seconds
```

### 58.6.4 基于优先级的转储

服务注册时携带转储优先级级别，dumpsys 可以按优先级过滤：

```cpp
// From dumpsys.cpp
static bool ConvertPriorityTypeToBitmask(const String16& type,
                                          int& bitmask) {
    if (type == PriorityDumper::PRIORITY_ARG_CRITICAL) {
        bitmask = IServiceManager::DUMP_FLAG_PRIORITY_CRITICAL;
        return true;
    }
    if (type == PriorityDumper::PRIORITY_ARG_HIGH) {
        bitmask = IServiceManager::DUMP_FLAG_PRIORITY_HIGH;
        return true;
    }
    if (type == PriorityDumper::PRIORITY_ARG_NORMAL) {
        bitmask = IServiceManager::DUMP_FLAG_PRIORITY_NORMAL;
        return true;
    }
    return false;
}
```

用法：

```bash
# Dump only critical-priority services
adb shell dumpsys --priority CRITICAL

# Dump only high-priority services
adb shell dumpsys --priority HIGH

# Dump only normal-priority services
adb shell dumpsys --priority NORMAL
```

### 58.6.5 其他转储类型

除了标准的 `dump()` 调用，dumpsys 还支持多种备选信息查询：

```bash
# Show PID of the service host process
adb shell dumpsys --pid activity

# Show Binder stability information
adb shell dumpsys --stability activity

# Show thread usage
adb shell dumpsys --thread activity

# Show client PIDs
adb shell dumpsys --clients activity
```

这些以独立的转储类型标志实现：

```cpp
// From dumpsys.cpp - startDumpThread()
if (dumpTypeFlags & TYPE_PID) {
    status_t err = dumpPidToFd(service, remote_end, ...);
}
if (dumpTypeFlags & TYPE_STABILITY) {
    status_t err = dumpStabilityToFd(service, remote_end);
}
if (dumpTypeFlags & TYPE_THREAD) {
    status_t err = dumpThreadsToFd(service, remote_end);
}
if (dumpTypeFlags & TYPE_CLIENTS) {
    status_t err = dumpClientsToFd(service, remote_end);
}
if (dumpTypeFlags & TYPE_DUMP) {
    status_t err = service->dump(remote_end.get(), args);
}
```

### 58.6.6 必备 dumpsys 命令参考

以下是最有用的 dumpsys 命令的全面参考，涵盖每个主要子系统：

**Activity Manager（活动管理器）：**

```bash
# Full activity manager state
adb shell dumpsys activity

# Currently running activities
adb shell dumpsys activity activities

# Running services
adb shell dumpsys activity services

# Broadcast receivers
adb shell dumpsys activity broadcasts

# Content providers
adb shell dumpsys activity providers

# Recent tasks
adb shell dumpsys activity recents

# Process states
adb shell dumpsys activity processes

# Intent resolution
adb shell dumpsys activity intents

# OOM adjustment levels
adb shell dumpsys activity oom

# Specific package info
adb shell dumpsys activity package com.example.myapp

# Memory info for a process
adb shell dumpsys meminfo <pid_or_package>
```

**Window Manager（窗口管理器）：**

```bash
# Full window manager state
adb shell dumpsys window

# Window hierarchy
adb shell dumpsys window windows

# Display information
adb shell dumpsys window displays

# Input method state
adb shell dumpsys window input

# Policy state
adb shell dumpsys window policy

# Animator state
adb shell dumpsys window animator

# Tokens
adb shell dumpsys window tokens

# Visible apps
adb shell dumpsys window visible-apps
```

**Package Manager（包管理器）：**

```bash
# Full package manager dump
adb shell dumpsys package

# List all packages
adb shell dumpsys package packages

# Specific package
adb shell dumpsys package com.example.myapp

# Permission state
adb shell dumpsys package permissions

# Preferred activities
adb shell dumpsys package preferred-xml

# Shared users
adb shell dumpsys package shared-users

# Features
adb shell dumpsys package features
```

**SurfaceFlinger（图形系统）：**

```bash
# Full SurfaceFlinger state
adb shell dumpsys SurfaceFlinger

# Layer hierarchy
adb shell dumpsys SurfaceFlinger --list

# Display state
adb shell dumpsys SurfaceFlinger --display-id

# Frame statistics
adb shell dumpsys SurfaceFlinger --latency <window_name>

# GPU composition statistics
adb shell dumpsys SurfaceFlinger --timestats
```

**Battery and Power（电池与电源）：**

```bash
# Battery statistics
adb shell dumpsys batterystats

# Battery stats for a package
adb shell dumpsys batterystats <package>

# Reset battery stats
adb shell dumpsys batterystats --reset

# Power manager state
adb shell dumpsys power

# Device idle (Doze) state
adb shell dumpsys deviceidle

# CPU info
adb shell dumpsys cpuinfo
```

**Networking（网络）：**

```bash
# Network stats
adb shell dumpsys netstats

# Connectivity state
adb shell dumpsys connectivity

# Wi-Fi state
adb shell dumpsys wifi

# Telephony state
adb shell dumpsys telephony.registry
```

**Media（媒体）：**

```bash
# Audio state
adb shell dumpsys audio

# Media session state
adb shell dumpsys media_session

# Camera state
adb shell dumpsys media.camera
```

**Miscellaneous（其他）：**

```bash
# Input system state
adb shell dumpsys input

# Notification state
adb shell dumpsys notification

# Alarm manager
adb shell dumpsys alarm

# Job scheduler
adb shell dumpsys jobscheduler

# Sensor service
adb shell dumpsys sensorservice

# USB state
adb shell dumpsys usb

# Account information
adb shell dumpsys account

# List all services
adb shell dumpsys -l

# Proto format output (for machine parsing)
adb shell dumpsys --proto <service>
```

### 58.6.7 dumpsys 命令行参考

```
Usage: dumpsys
         To dump all services.
or:
       dumpsys [-t TIMEOUT] [--priority LEVEL] [--clients] [--dump]
               [--pid] [--thread]
               [--help | -l | --skip SERVICES | SERVICE [ARGS]]

Options:
  --help           Show help
  -l               Only list services, do not dump them
  -t TIMEOUT_SEC   Timeout in seconds (default 10)
  -T TIMEOUT_MS    Timeout in milliseconds (default 10000)
  --clients        Dump client PIDs instead of usual dump
  --dump           Ask the service to dump itself (default)
  --pid            Dump PID instead of usual dump
  --proto          Filter services that support proto dumps
  --priority LEVEL Filter by priority (CRITICAL|HIGH|NORMAL)
  --skip SERVICES  Dump all except listed services (comma-separated)
  --stability      Dump binder stability information
  --thread         Dump thread usage
```

---
## 58.7 Winscope：窗口和表面追踪（Window and Surface Tracing）

### 58.7.1 概览（Overview）

Winscope 是一个基于 Web 的工具，用于检查窗口和表面状态（window and surface state）。它从 WindowManagerService 和 SurfaceFlinger 捕获快照，以可视化任意时间点的完整窗口层次结构。

其源代码位于 `development/tools/winscope/`。

```mermaid
graph TB
    subgraph "On Device"
        WMS_W["WindowManagerService"]
        SF_W["SurfaceFlinger"]
        TRANS["Transactions trace"]
        LAYERS["Layers trace"]
        WM_TRACE["WM trace"]
        INPUT_W["InputManager trace"]
    end

    subgraph "Collection"
        ADB_W["adb shell"]
        PROXY["winscope_proxy.py"]
    end

    subgraph "Winscope Web App"
        UPLOAD["Trace upload"]
        TIMELINE["Timeline view"]
        HIERARCHY["Window hierarchy"]
        SURFACE["Surface visualization"]
        PROPERTIES["Property inspector"]
    end

    WMS_W --> WM_TRACE
    SF_W --> LAYERS
    SF_W --> TRANS

    ADB_W --> WM_TRACE
    ADB_W --> LAYERS
    ADB_W --> TRANS

    PROXY --> WM_TRACE
    PROXY --> LAYERS

    WM_TRACE --> UPLOAD
    LAYERS --> UPLOAD
    TRANS --> UPLOAD
    INPUT_W --> UPLOAD

    UPLOAD --> TIMELINE
    UPLOAD --> HIERARCHY
    UPLOAD --> SURFACE
    UPLOAD --> PROPERTIES
```

### 58.7.2 捕获追踪（Capturing Traces）

**SurfaceFlinger 追踪：**

```bash
# Start SurfaceFlinger layer trace
adb shell su root service call SurfaceFlinger 1025 i32 1

# Stop SurfaceFlinger layer trace
adb shell su root service call SurfaceFlinger 1025 i32 0

# Pull the trace
adb pull /data/misc/wmtrace/layers_trace.winscope .

# Start transaction trace
adb shell su root service call SurfaceFlinger 1041 i32 1

# Stop transaction trace
adb shell su root service call SurfaceFlinger 1041 i32 0
adb pull /data/misc/wmtrace/transactions_trace.winscope .
```

**WindowManager 追踪：**

```bash
# Start WM trace
adb shell wm tracing start

# Stop WM trace
adb shell wm tracing stop

# Pull the trace
adb pull /data/misc/wmtrace/wm_trace.winscope .
```

**使用 Winscope 代理（推荐）：**

```bash
# Start the proxy
python3 development/tools/winscope/src/adb/winscope_proxy.py

# Open Winscope in browser
# Navigate to winscope.googleplex.com or a local build
# Connect to the proxy for direct device interaction
```

### 58.7.3 Winscope 功能（Winscope Features）

Winscope 提供多种分析视图：

| 视图 | 用途 |
|------|---------|
| **时间线（Timeline）** | 按时间拖动，查看状态变化 |
| **窗口层次结构（Window hierarchy）** | 所有窗口、任务、活动的树状视图 |
| **层级层次结构（Layer hierarchy）** | SurfaceFlinger 层级树及其属性 |
| **表面可视化（Surface visualization）** | 可见表面 2D/3D 渲染 |
| **过渡（Transitions）** | Shell 过渡动画 |
| **属性（Properties）** | 所选项目的详细属性 |
| **输入（Input）** | 输入事件分发的可视化 |

### 58.7.4 常见 Winscope 用例（Common Winscope Use Cases）

1. **窗口重叠调试（Window overlap debugging）**：识别 Z 顺序中可能遮挡内容的意外窗口。

2. **过渡动画问题（Transition animation issues）**：逐帧遍历 Shell 过渡，查找动画卡顿。

3. **表面泄漏检测（Surface leak detection）**：查找在其所属 Activity 被销毁后仍然保持分配的 Surface。

4. **输入法（键盘）布局问题（IME (keyboard) layout issues）**：在软键盘可见时检查窗口堆栈，调试调整大小/平移行为。

5. **多屏调试（Multi-display debugging）**：检查窗口在多个逻辑显示上的放置情况。

### 58.7.5 解读 Winscope 数据（Interpreting Winscope Data）

分析 Winscope 追踪时，重点关注以下关键属性：

**需要检查的窗口属性：**

| 属性 | 检查内容 |
|----------|--------------|
| `mIsVisible` | 窗口是否实际可见？ |
| `mSurfaceControl` | 是否拥有有效的 Surface？ |
| `mFrame` | 在屏幕上的位置和大小 |
| `mFlags` | 窗口标志（FLAG_NOT_TOUCHABLE、FLAG_SECURE 等） |
| `mInputChannel` | 输入是否分发到此窗口？ |
| `mAnimating` | 窗口是否正在动画中？ |
| `mTaskId` | 哪个任务拥有此窗口？ |

**需要检查的 SurfaceFlinger 层级属性：**

| 属性 | 检查内容 |
|----------|--------------|
| `z` | 层级树中的 Z 顺序 |
| `bounds` | 可见边界 |
| `color.alpha` | 透明度 |
| `bufferTransform` | 应用的旋转/翻转 |
| `compositionType` | 客户端与设备合成 |
| `isOpaque` | 是否可以跳过后面的层级？ |
| `damage` | 该帧的脏区域 |

### 58.7.6 调试窗口焦点问题（Debugging Window Focus Issues）

Winscope 的一个常见用例是调试与焦点相关的问题：

```mermaid
flowchart TD
    A["User reports input goes to wrong window"]
    A --> B["Capture WM trace during reproduce"]
    B --> C["Open in Winscope"]
    C --> D["Find the timestamp of the misbehavior"]
    D --> E["Check which window has input focus"]
    E --> F{"Expected window has focus?"}
    F -- No --> G["Check window visibility and z-order"]
    G --> H["Check FLAG_NOT_FOCUSABLE<br/>and FLAG_NOT_TOUCHABLE"]
    F -- Yes --> I["Check InputDispatcher state<br/>via dumpsys input"]
```

---
## 58.8 bugreport 和 bugreportz

### 58.8.1 架构

bugreport 是设备状态的全量快照，由 `dumpstate` 服务（`frameworks/native/cmds/dumpstate/`）实现。它将日志、系统属性、服务转储和诊断命令聚合到一个 ZIP 文件中。

```mermaid
graph TB
    subgraph "Trigger"
        ADB_BR["adb bugreport"]
        UI["Settings > Bug report"]
        API["BugreportManager API"]
    end

    subgraph "dumpstate (frameworks/native/cmds/dumpstate/)"
        DS_MAIN["dumpstate.cpp"]
        DS_UTIL["DumpstateUtil"]
        POOL["DumpPool (parallel)"]
        TASK["TaskQueue"]
        PROGRESS["Progress tracking"]
    end

    subgraph "Data Sources"
        LOGCAT_BR["logcat (all buffers)"]
        DUMPSYS_BR["dumpsys (all services)"]
        PROCS["Process state (/proc)"]
        PROPS["System properties"]
        TOMBSTONES_BR["Recent tombstones"]
        KERNEL_BR["Kernel logs (dmesg)"]
        ANR["ANR traces"]
        NETWORK["Network diagnostics"]
        STORAGE["Storage statistics"]
        HAL["HAL dumps (IDumpstateDevice)"]
    end

    subgraph "Output"
        ZIP["bugreport-{device}-{date}.zip"]
        TEXT["main text dump"]
        PROTO_BR["Protobuf sections"]
        SCREENSHOTS["Screenshot(s)"]
    end

    ADB_BR --> DS_MAIN
    UI --> DS_MAIN
    API --> DS_MAIN

    DS_MAIN --> POOL
    POOL --> LOGCAT_BR
    POOL --> DUMPSYS_BR
    POOL --> PROCS
    POOL --> PROPS
    POOL --> TOMBSTONES_BR
    POOL --> KERNEL_BR
    POOL --> ANR
    POOL --> NETWORK
    POOL --> STORAGE
    POOL --> HAL

    DS_MAIN --> TASK
    TASK --> ZIP
    ZIP --> TEXT
    ZIP --> PROTO_BR
    ZIP --> SCREENSHOTS
```

### 58.8.2 bugreport 与 bugreportz

| 工具 | 来源 | 输出 | 使用场景 |
|------|--------|--------|----------|
| `bugreport` | `frameworks/native/cmds/bugreport/bugreport.cpp` | 文本到标准输出 | 遗留、简单 |
| `bugreportz` | `frameworks/native/cmds/bugreportz/bugreportz.cpp` | ZIP 文件路径 | 现代、全面 |
| `adb bugreport` | adb 客户端 | 下载 ZIP | 推荐方法 |

现代工作流：

```bash
# Recommended: adb bugreport automatically uses bugreportz
adb bugreport ./bugreport.zip

# Generates: bugreport-<device>-<date>.zip
```

### 58.8.3 Bugreport 内容

一个典型的 bugreport ZIP 包含：

```
bugreport-device-2024-01-15-14-30-00.zip
  |-- bugreport-device-2024-01-15-14-30-00.txt   (main dump)
  |-- version.txt                                 (format version)
  |-- dumpstate_board.bin                         (HAL binary data)
  |-- proto/
  |     |-- battery_stats.proto
  |     |-- window_manager.proto
  |     |-- ...
  |-- lshal-debug/
  |     |-- android.hardware.graphics.composer@2.4
  |     |-- ...
  |-- screenshot.png
```

主要文本转储包括（按顺序）：

1. 系统构建信息
2. 运行时间和日期
3. 系统属性
4. 进程和线程列表
5. **logcat** 输出（main、system、crash、events、radio 缓冲区）
6. 每个服务的 **dumpsys** 输出
7. 内核日志（dmesg）
8. 最近的 tombstone
9. ANR 跟踪信息
10. 文件系统状态
11. 网络诊断
12. 电池统计信息
13. 内存信息
14. 磁盘使用情况

### 58.8.4 进度跟踪

`dumpstate.h` 中的 `Progress` 类提供向 UI 或 adb 的实时进度报告：

```cpp
// frameworks/native/cmds/dumpstate/dumpstate.h
class Progress {
  public:
    static const int kDefaultMax;  // empirical estimate
    explicit Progress(const std::string& path = "");
    // ...
};

class DurationReporter {
  public:
    explicit DurationReporter(const std::string& title,
                              bool logcat_only = false,
                              bool verbose = false,
                              int duration_fd = STDOUT_FILENO);
    ~DurationReporter();
  private:
    std::string title_;
    uint64_t started_;
};
```

### 58.8.5 dumpstate 内部机制

`frameworks/native/cmds/dumpstate/dumpstate.h` 中的 `Dumpstate` 类负责编排整个 bugreport 收集过程。关键架构特性：

**使用 DumpPool 并行收集**：现代 dumpstate 使用线程池（`DumpPool`）并行收集独立的部分，显著缩短了 bugreport 生成的总时间：

```mermaid
graph TB
    subgraph "DumpPool (parallel execution)"
        T1["Thread 1:<br/>logcat main"]
        T2["Thread 2:<br/>logcat system"]
        T3["Thread 3:<br/>dumpsys activity"]
        T4["Thread 4:<br/>dmesg"]
        T5["Thread 5:<br/>procfs reads"]
    end

    subgraph "TaskQueue (ordered assembly)"
        Q1["Section: Build info"]
        Q2["Section: System props"]
        Q3["Section: Logcat (main)"]
        Q4["Section: Logcat (system)"]
        Q5["Section: Dumpsys"]
        QN["Section: Kernel log"]
    end

    subgraph "Output"
        ZIP_O["bugreport.zip"]
    end

    T1 --> Q3
    T2 --> Q4
    T3 --> Q5
    T4 --> QN
    T5 --> Q2

    Q1 --> ZIP_O
    Q2 --> ZIP_O
    Q3 --> ZIP_O
    Q4 --> ZIP_O
    Q5 --> ZIP_O
    QN --> ZIP_O
```

**HAL 集成**：dumpstate 调用供应商 HAL（`IDumpstateDevice`）以包含硬件特定的诊断数据：

```cpp
// Simplified from dumpstate.cpp
void Dumpstate::DumpstateBoard() {
    auto dumpstate_device = IDumpstateDevice::getService();
    if (dumpstate_device != nullptr) {
        dumpstate_device->dumpstateBoard(handle, mode, deadline);
    }
}
```

**持续时间跟踪**：每个部分都使用 `DurationReporter` 计时，从而了解哪些部分较慢并可能需要优化：

```cpp
class DurationReporter {
  public:
    explicit DurationReporter(const std::string& title, ...);
    ~DurationReporter();  // Logs elapsed time on destruction
  private:
    std::string title_;
    uint64_t started_;
};
```

### 58.8.6 分析 Bugreport

**手动分析：**

```bash
# Unzip
unzip bugreport-*.zip

# Search for crashes
grep -n "FATAL EXCEPTION" bugreport-*.txt

# Search for ANRs
grep -n "ANR in" bugreport-*.txt

# Find tombstones
grep -n "Tombstone" bugreport-*.txt

# Check battery drain
grep -n "Battery Stats" bugreport-*.txt
```

**使用 Battery Historian：**

```bash
# Upload bugreport to Battery Historian web interface
# https://bathist.ef.lc/ (or self-hosted)

# Or run locally:
docker run -p 9999:9999 gcr.io/battery-historian/stable
# Upload zip to http://localhost:9999
```

---
## 58.9 墓碑文件（Tombstones）与 debuggerd

### 58.9.1 架构概述

当原生进程崩溃时，Android 的 `debuggerd` 基础设施会捕获一个墓碑文件（tombstone）——一份包含寄存器、回溯、内存映射和打开文件等信息的详细崩溃转储。该功能在 `system/core/debuggerd/` 中实现。

```mermaid
graph TB
    subgraph "Crash Flow"
        direction TB
        CRASH["Process receives fatal signal<br/>(SIGSEGV, SIGABRT, etc.)"]
        HANDLER["debuggerd_handler.cpp<br/>(signal handler)"]
        PSEUDO["Pseudothread<br/>(clone'd thread)"]
        CRASH_DUMP["crash_dump<br/>(crash_dump.cpp)"]
        TOMBSTONED_D["tombstoned<br/>(tombstoned.cpp)"]
        TOMBSTONE_FILE["Tombstone file<br/>(/data/tombstones/)"]
        AM_NOTIFY["ActivityManager<br/>notification"]
    end

    CRASH --> HANDLER
    HANDLER --> PSEUDO
    PSEUDO --> CRASH_DUMP
    CRASH_DUMP --> TOMBSTONED_D
    TOMBSTONED_D --> TOMBSTONE_FILE
    CRASH_DUMP --> AM_NOTIFY
```

### 58.9.2 信号处理器：debuggerd_handler

每个原生进程都通过 `system/core/debuggerd/handler/debuggerd_handler.cpp` 注册了一个信号处理器。该处理器捕获致命信号并产生 `crash_dump` 进程：

```cpp
// system/core/debuggerd/handler/debuggerd_handler.cpp
#define CRASH_DUMP_NAME "crash_dump64"  // or crash_dump32
#define CRASH_DUMP_PATH "/apex/com.android.runtime/bin/" CRASH_DUMP_NAME
```

该处理器遵循严格的安全规则：

- 它在信号上下文中运行，因此不能使用 `malloc`、锁或大多数 libc 函数。
- 它使用 `clone()` 创建一个「伪线程」，使其能够安全地调用 `execle()` 来产生 `crash_dump`。
- 它通过管道（pipe）传递崩溃信息（寄存器、siginfo、ucontext）。

### 58.9.3 CrashInfo 协议

处理器通过管道向 `crash_dump` 发送崩溃信息，使用 `system/core/debuggerd/protocol.h` 中的 `CrashInfo` 结构体：

```cpp
// system/core/debuggerd/protocol.h
struct CrashInfoDataCommon {
  uint32_t version;
  siginfo_t siginfo;
  ucontext_t ucontext;
  uintptr_t abort_msg_address;
};

struct CrashInfoDataDynamic {
  uintptr_t fdsan_table_address;
  uintptr_t gwp_asan_state;
  uintptr_t gwp_asan_metadata;
  uintptr_t scudo_stack_depot;
  uintptr_t scudo_region_info;
  uintptr_t scudo_ring_buffer;
  size_t scudo_ring_buffer_size;
  size_t scudo_stack_depot_size;
  bool recoverable_crash;
  uintptr_t crash_detail_page;
};

struct CrashInfo {
  CrashInfoDataCommon c;
  CrashInfoDataDynamic d;
};
```

动态部分包含以下地址：

- **fdsan 表**：文件描述符净化器（sanitizer）状态
- **GWP-ASan**：基于采样的内存错误检测状态
- **Scudo**：堆分配器元数据，用于检测释放后使用（use-after-free）和缓冲区溢出

### 58.9.4 crash_dump：数据收集器

`crash_dump`（`system/core/debuggerd/crash_dump.cpp`）是主要工作单元。其操作遵循以下序列：

```mermaid
sequenceDiagram
    participant Handler as Signal Handler
    participant PT as Pseudothread
    participant CD as crash_dump
    participant Kernel as Kernel
    participant TS as tombstoned
    participant AM as ActivityManager

    Handler->>PT: clone()
    PT->>CD: execle("crash_dump64")

    Note over CD: ParseArgs(target_tid, pseudothread_tid, dump_type)

    CD->>CD: alarm(30s) -- timeout safety

    loop For each thread
        CD->>Kernel: PTRACE_SEIZE(tid)
        CD->>Kernel: PTRACE_INTERRUPT(tid)
        CD->>Kernel: Read registers
        CD->>CD: Read thread name, SELinux label
    end

    CD->>PT: Signal to fork VM process
    PT->>Kernel: clone() -> vm_pid
    CD->>Kernel: PTRACE_DETACH(all threads)

    Note over CD: drop_capabilities()

    CD->>TS: connect_tombstone_server()
    TS-->>CD: output_fd, proto_fd

    alt Backtrace mode
        CD->>CD: dump_backtrace()
    else Tombstone mode
        CD->>CD: engrave_tombstone()
    end

    CD->>AM: activity_manager_notify()
    CD->>TS: notify_completion()
```

`crash_dump.cpp` 中的关键代码点：

1. **线程枚举**：使用 procinfo 中的 `GetProcessTids()` 查找所有线程。
2. **寄存器读取**：使用 `ptrace(PTRACE_SEIZE)` 和 `PTRACE_INTERRUPT` 停止线程并读取寄存器，尽量避免干扰进程。
3. **VM 进程快照**：复制目标进程地址空间的一个副本，使 `crash_dump` 能够在线程恢复后仍能读取内存。
4. **客户架构支持**：对于在 NativeBridge（例如 x86 上的 ARM）下运行的进程，`ReadGuestRegisters()` 从 TLS 提取转换后的架构的寄存器状态。
5. **栈展开**：使用 `unwindstack::AndroidRemoteUnwinder` 从 VM 进程快照生成回溯（backtraces）。

### 58.9.5 tombstoned：存储管理器

`tombstoned`（`system/core/debuggerd/tombstoned/tombstoned.cpp`）管理墓碑文件的存储和拦截注册：

```cpp
// tombstoned.cpp (simplified)
class CrashQueue {
 public:
  CrashQueue(const std::string& dir_path,
             const std::string& file_name_prefix,
             size_t max_artifacts,
             size_t max_concurrent_dumps,
             bool supports_proto,
             bool world_readable);
  // ...
};
```

tombstoned 维护三个独立的队列：

- **原生崩溃**：存储为 `/data/tombstones/` 下的 `tombstone_XX`
- **Java 跟踪**：用于 ANR 分析
- **拦截**：由希望接收崩溃数据而不是写入磁盘的调试器注册

通信使用三个具名套接字（named sockets）：

```cpp
// system/core/debuggerd/protocol.h
constexpr char kTombstonedCrashSocketName[] = "tombstoned_crash";
constexpr char kTombstonedJavaTraceSocketName[] = "tombstoned_java_trace";
constexpr char kTombstonedInterceptSocketName[] = "tombstoned_intercept";
```

### 58.9.6 墓碑文件格式

一个墓碑文件包含多个部分：

```
*** *** *** *** *** *** *** *** *** *** *** *** *** *** *** ***
Build fingerprint: 'google/crosshatch/crosshatch:14/AP1A.12345/...'
Revision: 'MP1.0'
ABI: 'arm64'
Timestamp: 2024-01-15 14:30:00.123456789+0000
Process uptime: 523s
Cmdline: /system/bin/myservice
pid: 12345, ppid: 1, tid: 12345, name: myservice  >>> /system/bin/myservice <<<
uid: 1000
tagged_addr_ctrl: 0x0000000000000001 (PR_TAGGED_ADDR_ENABLE)
signal 11 (SIGSEGV), code 1 (SEGV_MAPERR), fault addr 0x0000000000000000
    x0  0x0000007b4c123450  x1  0x0000000000000000  x2  0x0000000000000010
    x3  0x0000007b4c123460  x4  0x0000000000000001  x5  0x0000000000000000
    ...
    sp  0x0000007fc8765400  lr  0x0000007b4c001234  pc  0x0000007b4c005678

backtrace:
      #00 pc 0000000000005678  /system/lib64/libmyservice.so (MyFunc+24)
      #01 pc 0000000000001234  /system/lib64/libmyservice.so (main+56)
      #02 pc 00000000000abcde  /apex/com.android.runtime/lib64/bionic/libc.so
                               (__libc_init+100)

stack:
         0000007fc8765380  0000000000000000
         0000007fc8765388  0000007b4c123450  /system/lib64/libmyservice.so
         ...

memory near x0 ([anon:scudo:primary]):
    0000007b4c123440 6f6c6c6548 726f5720 0021646c 00000000  HelloWorld!.....
    ...

open files:
    fd 0: /dev/null (unowned)
    fd 1: /dev/null (unowned)
    fd 2: /dev/null (unowned)
    fd 3: socket:[12345] (unowned)
    fd 4: /data/myservice/cache.db (owned by FILE* 0x7b4c200100)
    ...

memory map (165 entries):
    ...
    0000007b4c000000-0000007b4c010000 r-xp  /system/lib64/libmyservice.so
    0000007b4c010000-0000007b4c011000 r--p  /system/lib64/libmyservice.so
    0000007b4c011000-0000007b4c012000 rw-p  /system/lib64/libmyservice.so
    ...
```

### 58.9.7 Protobuf 格式的墓碑文件

现代墓碑文件也以 protobuf 格式写入，定义在 `system/core/debuggerd/proto/tombstone.proto` 中。protobuf 格式可被机器解析，并可转换为文本。顶层 `Tombstone` 消息携带崩溃进程的身份（`pid`、`tid`、`uid`）、父进程 ID（`ppid`，字段 29——添加该字段是为了让分类工具无需重新读取 `/proc` 就能将崩溃归因于其启动器或 zygote）、信号信息、寄存器集合、线程、内存映射以及 GWP-ASan/Scudo 的「原因」记录。它可以渲染为上面所示的经典文本布局：

```bash
# View proto tombstone as text
adb shell tombstone_symbolize /data/tombstones/tombstone_00.pb

# Or pull and process locally
adb pull /data/tombstones/tombstone_00.pb
```

### 58.9.8 读取和分析墓碑文件

**查找墓碑文件：**

```bash
# List recent tombstones
adb shell ls -la /data/tombstones/

# Read a tombstone
adb shell cat /data/tombstones/tombstone_00

# Pull all tombstones
adb pull /data/tombstones/ ./tombstones/
```

**分析工作流：**

```mermaid
flowchart TD
    A["Read tombstone"] --> B["Identify signal and fault address"]
    B --> C{"Signal type?"}

    C -- "SIGSEGV (11)" --> D["NULL deref? Check fault addr"]
    D -- "addr == 0x0" --> D1["Null pointer dereference"]
    D -- "addr in code range" --> D2["Code corruption / bad jump"]
    D -- "addr near stack" --> D3["Stack overflow"]
    D -- "other" --> D4["Use-after-free / wild pointer"]

    C -- "SIGABRT (6)" --> E["Check abort message"]
    E --> E1["Look for FORTIFY, fdsan,<br/>assertion failure messages"]

    C -- "SIGBUS (7)" --> F["Alignment / mapping error"]

    B --> G["Read backtrace"]
    G --> H["Identify crashing function"]
    H --> I["Cross-reference with source code"]

    B --> J["Check memory map"]
    J --> K["Verify fault address is<br/>mapped/unmapped"]

    B --> L["Check GWP-ASan / Scudo info"]
    L --> M["Memory error details<br/>(use-after-free, overflow)"]
```

**符号化墓碑文件：**

```bash
# Use ndk-stack for symbolization
adb logcat | ndk-stack -sym path/to/symbols/

# Or use addr2line directly
aarch64-linux-android-addr2line -f -e libmyservice.so 0x5678
```

### 58.9.9 手动使用 debuggerd

`debuggerd` 命令可用于触发运行中进程的转储：

```bash
# Generate a tombstone for a running process
adb shell debuggerd <pid>

# Generate just a backtrace
adb shell debuggerd -b <pid>

# Generate Java traces
adb shell debuggerd -j <pid>
```

### 58.9.10 ActivityManager 通知

当发生致命崩溃时，`crash_dump` 通过本地套接字通知 ActivityManager：

```cpp
// crash_dump.cpp
static bool activity_manager_notify(pid_t pid, int signal,
    const std::string& amfd_data, bool recoverable_crash) {
    unique_fd amfd(socket_local_client(
        "/data/system/ndebugsocket",
        ANDROID_SOCKET_NAMESPACE_FILESYSTEM, SOCK_STREAM));

    // Protocol: pid (32-bit), signal (32-bit), recoverable (byte), dump text
    uint32_t datum = htonl(pid);
    WriteFully(amfd, &datum, sizeof(datum));
    datum = htonl(signal);
    WriteFully(amfd, &datum, sizeof(datum));
    uint8_t recoverable_byte = recoverable_crash ? 1 : 0;
    WriteFully(amfd, &recoverable_byte, sizeof(recoverable_byte));
    WriteFully(amfd, amfd_data.c_str(), amfd_data.size() + 1);
    // ...
}
```

该通知触发熟悉的「应用已停止」对话框，并允许 ActivityManager 决定是否重新启动该进程。

### 58.9.11 libdebuggerd：墓碑文件生成

实际的墓碑文件内容由 `libdebuggerd`（`system/core/debuggerd/libdebuggerd/`）生成，其中包含格式化崩溃转储的逻辑：

| 文件 | 用途 |
|------|------|
| `tombstone.cpp` | 文本格式墓碑文件生成 |
| `tombstone_proto.cpp` | Protobuf 格式墓碑文件生成 |
| `tombstone_proto_to_text.cpp` | 从 protobuf 转换为文本 |
| `backtrace.cpp` | 仅包含回溯的转储（用于 `debuggerd -b`） |
| `utility.cpp` | 共享工具（内存转储、寄存器格式化） |
| `gwp_asan.cpp` | GWP-ASan 崩溃分析 |
| `scudo.cpp` | Scudo 分配器崩溃分析 |
| `open_files_list.cpp` | 打开文件描述符枚举 |

墓碑文件生成流程：

```mermaid
flowchart TD
    A["engrave_tombstone()"] --> B["Write header<br/>(build, ABI, timestamp)"]
    B --> C["Write signal info<br/>(signal number, fault address)"]
    C --> D["Write registers"]
    D --> E["Write backtrace<br/>(using AndroidRemoteUnwinder)"]
    E --> F["Write stack memory dump"]
    F --> G["Write memory near registers"]
    G --> H{"GWP-ASan state available?"}
    H -- Yes --> I["Write GWP-ASan report<br/>(allocation/deallocation stacks)"]
    H -- No --> J{"Scudo metadata available?"}
    J -- Yes --> K["Write Scudo report<br/>(heap corruption details)"]
    J -- No --> L["Write open files list"]
    I --> L
    K --> L
    L --> M["Write memory map"]
    M --> N["Write other thread backtraces"]
    N --> O["Write log tail"]
```

### 58.9.12 GWP-ASan 集成

GWP-ASan（一种基于采样的内存错误检测器）与 debuggerd 集成，为内存错误提供详细的崩溃信息。当 GWP-ASan 检测到错误时，墓碑文件包含：

- 分配回溯（内存分配的位置）
- 释放回溯（释放的位置，用于释放后使用）
- 错误类型（释放后使用、缓冲区溢出、缓冲区下溢、双重释放）
- 访问相对于分配的确切偏移量

```
Cause: [GWP-ASan]: Use After Free, 0 bytes into a 64-byte
    allocation at 0x7b4c123450

Allocated by thread 12345:
      #00 pc 0x1234  /system/lib64/libc.so (malloc+16)
      #01 pc 0x5678  /system/lib64/libmyservice.so (create_buffer+24)
      #02 pc 0x9abc  /system/lib64/libmyservice.so (init+80)

Deallocated by thread 12345:
      #00 pc 0x1240  /system/lib64/libc.so (free+16)
      #01 pc 0x5700  /system/lib64/libmyservice.so (destroy_buffer+24)
      #02 pc 0x9b00  /system/lib64/libmyservice.so (cleanup+64)
```

### 58.9.13 Scudo 分配器集成

Scudo（Android 的强化内存分配器）在检测到堆损坏时，也会在墓碑文件中报告详细信息：

- 块头损坏
- 无效释放（释放未分配的内存）
- 双重释放
- 通过隔离区检测到的缓冲区溢出

### 58.9.14 崩溃详情页面

`CrashInfoDataDynamic` 中的 `crash_detail_page` 字段允许进程注册自定义的崩溃详情字符串，这些字符串将包含在墓碑文件中。这对于应用程序提供发生崩溃时正在做的工作的上下文很有用。

### 58.9.15 wait_for_debugger

要交互式调试原生崩溃，请将系统属性 `debug.debuggerd.wait_for_debugger` 设置为 `true`。当崩溃发生时，`crash_dump` 会向崩溃进程发送 SIGSTOP 并打印一条消息：

```
***********************************************************

* Process 12345 has been suspended while crashing.
* To attach the debugger, run this on the host:
*

*     lldbclient.py -p 12345
*
***********************************************************
```

---
## 58.10 Android Studio Profiler 集成

### 58.10.1 架构

Android Studio 的 Profiler 为上述相同的基础工具提供了图形用户界面（GUI）。它通过 `adb forward` 与设备端代理通信。

```mermaid
graph TB
    subgraph "Android Studio"
        CPU_PROF["CPU Profiler"]
        MEM_PROF["Memory Profiler"]
        NET_PROF["Network Profiler"]
        ENERGY["Energy Profiler"]
        LAYOUT["Layout Inspector"]
        DB_INSP["Database Inspector"]
    end

    subgraph "Transport Layer"
        ADB_PROF["adb forward"]
        JDWP["JDWP Agent"]
        PERFD["perfd (legacy)"]
        PERF_AGENT["profiler agent"]
    end

    subgraph "On-Device Tools"
        SIMPRF_AS["simpleperf"]
        HEAPPROFD_AS["heapprofd"]
        PERFETTO_AS["Perfetto"]
        ART_PROF["ART profiling"]
        NETWORK_AGENT["Network agent"]
    end

    CPU_PROF --> ADB_PROF
    MEM_PROF --> ADB_PROF
    NET_PROF --> ADB_PROF
    ENERGY --> ADB_PROF

    ADB_PROF --> JDWP
    ADB_PROF --> PERF_AGENT

    PERF_AGENT --> SIMPRF_AS
    PERF_AGENT --> HEAPPROFD_AS
    PERF_AGENT --> PERFETTO_AS
    JDWP --> ART_PROF
    PERF_AGENT --> NETWORK_AGENT

    LAYOUT --> ADB_PROF
    DB_INSP --> ADB_PROF
```

### 58.10.2 CPU 分析器模式

| 模式 | 实现 | 输出 |
|------|------|------|
| **对 Java 方法采样** | ART 采样分析器 | 方法轨迹 |
| **对 Java 方法追踪** | ART 方法追踪（完整插桩） | 方法轨迹 |
| **对 C/C++ 函数采样** | simpleperf | 火焰图 |
| **对系统调用追踪** | Perfetto（atrace） | 系统轨迹 |

### 58.10.3 CPU 分析的工作原理

**Java 方法采样**使用 ART 运行时内置的采样分析器，该分析器会周期性地记录 Java 调用栈，而无需对每个方法进入/退出进行插桩。

**原生采样**底层使用 simpleperf：

1. Android Studio 通过适当的 PID 和采样率配置 simpleperf。
2. simpleperf 使用 `perf_event_open()` 收集样本。
3. 样本通过传输代理流式传输回主机。
4. Android Studio 在 UI 中渲染火焰图。

**系统轨迹**使用 Perfetto：

1. 根据用户选择生成 `TraceConfig`。
2. `perfetto` 记录系统级事件。
3. 拉取轨迹文件并加载到 Android Studio 的轨迹查看器中，该查看器与 Perfetto UI 共享代码。

### 58.10.4 内存分析器模式

| 模式 | 实现 | 显示内容 |
|------|------|----------|
| **Java 堆转储** | `Debug.dumpHprofData()` | 所有存活的 Java 对象 |
| **原生堆转储** | heapprofd | 带调用栈的原生分配 |
| **分配追踪** | ART 分配回调 | 每个对象的分配位置 |
| **泄漏检测** | hprof + leak canary 逻辑 | 疑似泄漏的 Activity/Fragment |

### 58.10.5 Profileable 与 Debuggable

对于分析发布版本：

```xml
<!-- AndroidManifest.xml -->
<application
    android:profileableByShell="true"
    ...>
```

这允许 simpleperf 和 heapprofd 在不要求 `debuggable=true` 的情况下附加，因为 `debuggable=true` 会禁用编译器优化并给出误导性的性能数据。

| 属性 | CPU 分析 | 堆分析 | Java 调试 | 性能影响 |
|------|----------|--------|-----------|----------|
| `debuggable=true` | 是 | 是 | 是 | 显著 |
| `profileable=true` | 是 | 是 | 否 | 轻微 |
| 两者都不是 | 否 | 否 | 否 | 无 |
## 58.11 GPU 调试（GPU Debugging）

### 58.11.1 概述

在 Android 上进行 GPU 调试需要专门的工具，因为 GPU 操作是异步的且在独立硬件上执行。

```mermaid
graph TB
    subgraph "Application"
        GL["OpenGL ES / Vulkan"]
    end

    subgraph "GPU Debugging Tools"
        RENDERDOC["RenderDoc"]
        GAPID["GAPID (AGI)"]
        LAYERS["Vulkan Validation Layers"]
        GPU_INSP["Android GPU Inspector"]
        SYSTRACE["Perfetto GPU counters"]
    end

    subgraph "Driver Layer"
        HAL_G["Graphics HAL"]
        DRIVER["GPU Driver"]
        VALIDATION["VK_LAYER_KHRONOS_validation"]
    end

    subgraph "GPU Hardware"
        GPU["GPU"]
    end

    GL --> RENDERDOC
    GL --> GAPID
    GL --> LAYERS
    GL --> GPU_INSP

    RENDERDOC --> HAL_G
    GAPID --> HAL_G
    LAYERS --> VALIDATION
    GPU_INSP --> HAL_G
    SYSTRACE --> HAL_G

    HAL_G --> DRIVER
    VALIDATION --> DRIVER
    DRIVER --> GPU
```

### 58.11.2 Vulkan 验证层（Vulkan Validation Layers）

Vulkan 验证层可在运行时捕获 API 误用。在 Android 上无需重新编译即可启用：

```bash
# Push validation layers to device
adb push libVkLayer_khronos_validation.so /data/local/tmp/

# Enable layers for a specific app
adb shell settings put global enable_gpu_debug_layers 1
adb shell settings put global gpu_debug_app com.example.myapp
adb shell settings put global gpu_debug_layers VK_LAYER_KHRONOS_validation
adb shell settings put global gpu_debug_layer_app com.example.myapp

# View validation messages in logcat
adb logcat -s vulkan
```

常见验证错误：

- **缺少同步**：在写入完成前读取资源。
- **无效使用标志**：使用未设置相应使用位的缓冲区。
- **描述符集错误**：绑定不兼容或已过期的描述符。
- **渲染通道错误**：附着使用不正确或子通道依赖关系错误。

### 58.11.3 Android GPU 检查器（Android GPU Inspector，AGI）

AGI（原名 GAPID）提供帧级 GPU 调试功能：

1. **帧捕获**：拦截 Vulkan/GLES 命令的单个帧。
2. **状态检查**：在任何绘制调用处检查完整的 GPU 状态。
3. **纹理/缓冲区查看**：检查资源内容。
4. **着色器调试**：逐步执行着色器。
5. **性能计数器**：读取 GPU 硬件计数器。

```bash
# AGI uses a layered approach - push the AGI layer
adb push libgapii.so /data/local/tmp/

# Configure for an app
adb shell am start -n com.example.myapp/.MainActivity \
    --es gapii_interceptor /data/local/tmp/libgapii.so
```

### 58.11.4 RenderDoc

RenderDoc 是一款支持 Android Vulkan 的开源帧调试器：

```bash
# Push RenderDoc layer
adb push libVkLayer_RENDERDOC_Capture.so /data/local/tmp/

# Configure Vulkan layers
adb shell settings put global gpu_debug_layers \
    VK_LAYER_RENDERDOC_Capture
adb shell settings put global gpu_debug_app com.example.myapp
```

### 58.11.5 使用 Perfetto 进行 GPU 性能分析（GPU Profiling with Perfetto）

Perfetto 在支持的硬件上与 GPU 计数器集成：

```protobuf
# gpu_trace.pbtxt
data_sources {
    config {
        name: "gpu.counters"
        gpu_counter_config {
            counter_period_ns: 1000000  # 1ms
            counter_ids: 1              # GPU busy
            counter_ids: 2              # Fragment active
            counter_ids: 3              # Vertex active
        }
    }
}
data_sources {
    config {
        name: "gpu.renderstages"
    }
}
```

通过 Perfetto 可获取的关键 GPU 指标：

| 指标 | 描述 |
|------|------|
| GPU 繁忙率（GPU Busy） | GPU 主动处理的时间百分比 |
| 片段着色器活跃度（Fragment Active） | 片段着色器活动情况 |
| 顶点着色器活跃度（Vertex Active） | 顶点着色器活动情况 |
| GPU 频率（GPU Frequency） | 当前 GPU 时钟速度 |
| GPU 内存（GPU Memory） | VRAM 使用量 |
| 渲染阶段（Render stages） | 每次渲染通道的耗时 |

### 58.11.6 Overdraw 可视化（overdraw Visualization）

Android 提供内置的 Overdraw 可视化功能：

```bash
# Enable GPU overdraw debugging
adb shell setprop debug.hwui.overdraw show

# Disable
adb shell setprop debug.hwui.overdraw false

# Profile GPU rendering (shows colored bars)
adb shell setprop debug.hwui.profile true

# Show GPU rendering as bars on screen
adb shell setprop debug.hwui.profile visual_bars
```

Overdraw 颜色编码：

- **无色**：绘制一次（理想情况）
- **蓝色**：过度绘制 1 次
- **绿色**：过度绘制 2 次
- **粉色**：过度绘制 3 次
- **红色**：过度绘制 4 次以上（问题区域）

---
## 58.12 内存调试工具

### 58.12.1 内存分析概览

Android 提供了多层内存调试工具，每种工具针对不同类型的内存问题：

```mermaid
graph TB
    subgraph "Java Memory"
        HPROF["Java heap dump (hprof)"]
        ALLOC["Allocation tracking"]
        GC_LOG["GC logging"]
        LEAK["LeakCanary / AS Leak Detection"]
    end

    subgraph "Native Memory"
        HEAPPROFD_M["heapprofd"]
        MALLOC_DEBUG["malloc debug (libc_debug_malloc)"]
        ASAN["AddressSanitizer (ASan)"]
        HWASAN["HWAddressSanitizer (HWASan)"]
        GWP_ASAN["GWP-ASan (sampling)"]
        MEMTAG["Memory Tagging (MTE)"]
    end

    subgraph "Kernel Memory"
        MEMINFO["/proc/meminfo"]
        PROCMEM["/proc/{pid}/smaps"]
        ION["ION/DMA-BUF tracking"]
        LMK["LMK statistics"]
    end

    subgraph "Analysis Tools"
        DUMPSYS_MEM["dumpsys meminfo"]
        SHOWMAP["showmap"]
        PROCRANK["procrank"]
        LIBMEMUNREACHABLE["libmemunreachable"]
    end
```

### 58.12.2 malloc 调试

Android 的 bionic libc 包含一个调试 malloc 实现，可在运行时启用：

```bash
# Enable malloc debug for a specific app
adb shell setprop libc.debug.malloc.options "backtrace guard"
adb shell am restart com.example.myapp

# Available options:
# backtrace        - Record allocation backtraces
# backtrace_size=N - Maximum frames to record (default: 16)
# guard            - Add guard pages around allocations
# fill_on_alloc    - Fill allocated memory with 0xEB
# fill_on_free     - Fill freed memory with 0xEF
# leak_track       - Track all allocations for leak detection
# record_allocs    - Record all allocations to a file

# Dump current allocations
adb shell am dumpheap -n <pid> /data/local/tmp/native_heap.txt
```

### 58.12.3 AddressSanitizer（ASan）和 HWASan

ASan 和 HWASan 在运行时检测内存错误，各有不同的权衡：

| 特性 | ASan | HWASan | MTE |
|------|------|--------|-----|
| 开销（CPU） | 2倍 | 1.5-2倍 | ~3-5% |
| 开销（内存） | 2-3倍 | ~15% | ~3% |
| 检测释放后使用（use-after-free） | 是 | 是 | 是 |
| 检测缓冲区溢出（buffer overflow） | 是 | 是 | 是 |
| 检测栈损坏（stack corruption） | 是 | 是 | 否 |
| 可用版本 | 仅 Eng | Eng/userdebug | Arm v8.5+ |
| 采样 | 否 | 否 | 可按分配（per-allocation） |

### 58.12.4 showmap 和 procrank

```bash
# Show detailed memory map for a process
adb shell showmap <pid>

# Example output:
#   virtual                     shared   shared  private  private
#      size      RSS      PSS    clean    dirty    clean    dirty  object
#      ----     ----     ----    -----    -----    -----    -----  ------
#     12288     8192     4096        0     4096     4096        0  /system/lib64/libc.so
#      4096     4096     2048     2048        0        0     2048  [anon:stack]
#      ...

# Show memory usage for all processes (sorted by PSS)
adb shell dumpsys meminfo --package <package>

# Detailed per-process memory breakdown
adb shell dumpsys meminfo <pid>
```

### 58.12.5 libmemunreachable

Android 包含一个内置的内存泄漏检测器，可扫描堆中无法访问的分配：

```bash
# Trigger leak detection for a process
adb shell kill -47 <pid>  # SIGRTMIN+13

# Results appear in logcat
adb logcat -s memunreachable
```

---
## 58.13 应用无响应（ANR）分析

### 58.13.1 ANR 的成因

当应用的主线程在 5 秒内未响应输入事件，或广播接收器（BroadcastReceiver）未在超时期限内（前台 10 秒，后台 60 秒）完成时，就会发生应用无响应（ANR）事件。

```mermaid
flowchart TD
    A["User touches screen"] --> B["InputDispatcher sends event"]
    B --> C{"Main thread responds<br/>within 5 seconds?"}
    C -- Yes --> D["Normal operation"]
    C -- No --> E["InputDispatcher triggers ANR"]
    E --> F["ActivityManager notifies"]
    F --> G["Dump thread stacks"]
    G --> H["Write to /data/anr/traces.txt"]
    F --> I["Show 'App not responding' dialog"]
```

### 58.13.2 查找 ANR 信息

ANR 跟踪信息存储在多个位置：

```bash
# Current ANR traces
adb pull /data/anr/traces.txt

# In a bugreport, search for:
# 1. The ANR section
grep -n "ANR in" bugreport-*.txt

# 2. The thread dump at the time of ANR
grep -n "Cmd line:" bugreport-*.txt

# 3. CPU usage at ANR time
grep -A 20 "CPU usage from" bugreport-*.txt
```

### 58.13.3 阅读 ANR 跟踪信息

典型的 ANR 跟踪转储包含以下内容：

```
----- pid 12345 at 2024-01-15 14:30:00.123 -----
Cmd line: com.example.myapp
Build fingerprint: 'google/crosshatch/crosshatch:14/...'

"main" prio=5 tid=1 Blocked
  | group="main" sCount=1 ucsCount=0 flags=1 obj=0x72345678
  | sysTid=12345 nice=-10 cgrp=top-app sched=0/0 handle=0x7654321
  | state=S schedstat=( 1234567890 234567890 12345 )
  | stack=0x7ff0000000-0x7ff0002000 stackSize=8192KB
  at com.example.myapp.MyDatabase.query(MyDatabase.java:123)
  - waiting to lock <0xabcdef01> (a java.lang.Object)
    held by thread 15
  at com.example.myapp.MainActivity.onResume(MainActivity.java:45)
  at android.app.Activity.performResume(Activity.java:8321)
  ...

"DatabaseThread" prio=5 tid=15 Runnable
  | group="main" sCount=0 ucsCount=0 flags=0 obj=0x72345679
  at com.example.myapp.MyDatabase.bulkInsert(MyDatabase.java:456)
  ...
```

**分析步骤：**

1. **识别被阻塞的线程**：主线程状态显示为 "Blocked"，并且正在等待锁定另一个线程持有的对象。

2. **查找锁持有者**：线程 15（"DatabaseThread"）持有该锁，正在执行批量插入操作。

3. **根本原因**：后台线程上执行的长时间数据库操作持有一个锁，而主线程在 `onResume()` 期间需要该锁。

### 58.13.4 常见的 ANR 模式

| 模式 | 主线程状态 | 根本原因 |
|------|------------|----------|
| 锁竞争 | Blocked（等待锁定） | 后台线程持有锁 |
| 主线程 I/O | Native（在读/写中） | 主线程上的磁盘/网络访问 |
| Binder 停滞 | Native（在 Binder 事务中） | 远程服务响应慢 |
| 死锁 | Blocked（循环等待） | 两个线程互相等待 |
| GC 暂停 | WaitingForGcToComplete | 内存分配压力过大 |
| CPU 饥饿 | Runnable（但未运行） | 其他进程占用 CPU |

### 58.13.5 预防 ANR

```bash
# Enable strict mode to catch I/O on main thread during development
adb shell settings put global strict_mode_visual_indicator true

# Monitor ANR frequency with dumpsys
adb shell dumpsys activity processes | grep -A 5 "ANR"

# Get detailed ANR history
adb shell dumpsys activity anr-history
```

---
## 58.14 跨工具集成

### 58.14.1 各工具如何相互补充

没有任何单一工具能完整呈现所有信息。下表展示了根据你需要调查的层级应选择哪个工具：

```mermaid
graph LR
    subgraph "Problem Identification"
        LOGCAT_ID["logcat<br/>(errors, warnings)"]
        DUMPSYS_ID["dumpsys gfxinfo<br/>(frame stats)"]
        BUGREPORT_ID["bugreport<br/>(full snapshot)"]
    end

    subgraph "Temporal Analysis"
        PERFETTO_TA["Perfetto<br/>(timeline of events)"]
        WINSCOPE_TA["Winscope<br/>(window state over time)"]
    end

    subgraph "Statistical Profiling"
        SIMPLEPERF_SP["simpleperf<br/>(CPU hotspots)"]
        HEAPPROFD_SP["heapprofd<br/>(allocation hotspots)"]
    end

    subgraph "Crash Analysis"
        TOMB_CA["Tombstones<br/>(native crashes)"]
        LOGCAT_CA["logcat<br/>(Java crashes + ANR)"]
    end

    subgraph "State Inspection"
        DUMPSYS_SI["dumpsys<br/>(service state)"]
        PROCFS["/proc filesystem<br/>(kernel state)"]
    end

    LOGCAT_ID --> PERFETTO_TA
    DUMPSYS_ID --> PERFETTO_TA
    PERFETTO_TA --> SIMPLEPERF_SP
    PERFETTO_TA --> HEAPPROFD_SP
    BUGREPORT_ID --> TOMB_CA
    BUGREPORT_ID --> DUMPSYS_SI
```

### 58.14.2 结合使用 Perfetto 和 simpleperf

一种常见的工作流程是：先用 Perfetto 确定性能问题发生在**何时**，再用 simpleperf 在 CPU 层面找出**为何**发生：

1. **Perfetto 跟踪**：揭示主线程在滚动过程中的 `doFrame` 耗时 35ms，并且大部分时间花在 `draw()` 上。

2. **simpleperf record**：针对 Perfetto 识别出的时间窗口和线程进行采样，揭示 `SkImage::makeTextureImage()` 是 CPU 瓶颈。

3. **heapprofd**：确认每一帧都在分配新的位图，而不是复用缓存的位图。

### 58.14.3 以 bugreport 作为起点

对于用户反馈的问题（无法交互式收集跟踪数据时），bugreport 可作为切入点：

```mermaid
flowchart TD
    BUG["Receive bugreport.zip"]
    BUG --> UNZIP["Unzip and read main text"]

    UNZIP --> CRASH{"Contains crashes?"}
    CRASH -- Yes --> TOMB_ANAL["Analyze tombstone sections"]
    CRASH -- No --> ANR_CHECK{"Contains ANR?"}

    ANR_CHECK -- Yes --> ANR_ANAL["Read ANR trace files"]
    ANR_CHECK -- No --> PERF_CHECK{"Performance complaint?"}

    PERF_CHECK -- Yes --> GFXINFO["Read dumpsys gfxinfo section"]
    PERF_CHECK -- No --> STATE["Read relevant dumpsys sections"]

    TOMB_ANAL --> REPRODUCE["Reproduce on local device"]
    ANR_ANAL --> REPRODUCE
    GFXINFO --> REPRODUCE

    REPRODUCE --> LIVE_DEBUG["Use Perfetto + simpleperf<br/>for detailed analysis"]
```

---
## 58.15 高级主题

### 58.15.1 自定义 Perfetto 数据源

您可以在框架或应用代码中创建自定义 Perfetto 数据源：

```cpp
#include <perfetto/tracing.h>

// Define a custom data source
class MyDataSource : public perfetto::DataSource<MyDataSource> {
 public:
  void OnSetup(const SetupArgs&) override {}
  void OnStart(const StartArgs&) override {}
  void OnStop(const StopArgs&) override {}
};

PERFETTO_DECLARE_DATA_SOURCE_STATIC_MEMBERS(MyDataSource);
PERFETTO_DEFINE_DATA_SOURCE_STATIC_MEMBERS(MyDataSource);

// Register
perfetto::DataSourceDescriptor dsd;
dsd.set_name("com.example.my_data_source");
MyDataSource::Register(dsd);

// Write trace events
MyDataSource::Trace([](MyDataSource::TraceContext ctx) {
    auto packet = ctx.NewTracePacket();
    packet->set_timestamp(perfetto::TrackEvent::GetTraceTimeNs());
    // ... fill packet fields
});
```

### 58.15.2 自定义 atrace 类别

框架服务可以注册自定义 atrace 类别：

```cpp
#define ATRACE_TAG ATRACE_TAG_APP

void MyService::processRequest() {
    ATRACE_CALL();  // Traces the full function

    {
        ATRACE_NAME("decode_phase");
        // ... decoding work
    }

    {
        ATRACE_NAME("render_phase");
        // ... rendering work
    }

    ATRACE_INT("queue_depth", queue_.size());  // Counter
}
```

### 58.15.3 直接访问内核 ftrace

如需进行超出 Perfetto 所提供范围的内核级调试，您可以直接访问 ftrace：

```bash
# Mount tracefs if needed
adb shell mount -t tracefs tracefs /sys/kernel/tracing

# List available events
adb shell cat /sys/kernel/tracing/available_events | head -20

# Enable specific events
adb shell "echo 1 > /sys/kernel/tracing/events/sched/sched_switch/enable"
adb shell "echo 1 > /sys/kernel/tracing/events/sched/sched_wakeup/enable"

# Set buffer size
adb shell "echo 4096 > /sys/kernel/tracing/buffer_size_kb"

# Start tracing
adb shell "echo 1 > /sys/kernel/tracing/tracing_on"

# ... reproduce issue ...

# Stop and read
adb shell "echo 0 > /sys/kernel/tracing/tracing_on"
adb shell cat /sys/kernel/tracing/trace > ftrace_output.txt
```

### 58.15.4 使用 lldb 进行远程调试

用于交互式原生调试：

```bash
# Start lldb-server on device
adb push lldb-server /data/local/tmp/
adb shell /data/local/tmp/lldb-server platform \
    --listen "*:5039" --server

# On host
lldb
(lldb) platform select remote-android
(lldb) platform connect connect://localhost:5039
(lldb) process attach --pid <pid>

# Or use the convenience script
python3 development/scripts/lldbclient.py -p <pid>
```

### 58.15.5 strace 与 seccomp 注意事项

`strace` 可用于系统调用跟踪，但请注意 Android 的 seccomp 过滤器可能会产生干扰：

```bash
# Trace system calls for a process
adb shell strace -f -p <pid> -o /data/local/tmp/strace.txt

# Trace a specific command
adb shell strace -f -e trace=open,read,write ls /data/

# Note: strace adds significant overhead and should not be used
# for performance-sensitive measurements
```

### 58.15.6 GDB 与 LLDB

Android 已从 GDB 迁移至 LLDB 用于原生调试：

| 特性 | GDB（旧版） | LLDB（当前） |
|------|-------------|--------------|
| 主要工具 | `gdbclient.py` | `lldbclient.py` |
| 服务端 | `gdbserver` | `lldb-server` |
| 脚本语言 | Python（GDB API） | Python（LLDB API） |
| 集成 | NDK r24 及更早版本 | NDK r25+ |
| 平台支持 | 已弃用 | 活跃开发中 |

### 58.15.7 调试 SELinux 拒绝问题

SELinux 审计消息会出现在 logcat 中，并可能阻止调试工具运行：

```bash
# Find SELinux denials
adb logcat -d | grep "avc:  denied"

# Check current SELinux mode
adb shell getenforce

# Temporarily set permissive (userdebug builds only)
adb shell setenforce 0

# Generate a policy fix from denials
adb logcat -d | grep "avc:" | audit2allow -p policy
```

---
## 58.16 性能调试系统属性参考

Android 提供了大量控制调试行为的系统属性：

| 属性 | 值 | 作用 |
|----------|--------|--------|
| `debug.debuggerd.wait_for_debugger` | `true`/`false` | 在崩溃时暂停以等待调试器附加 |
| `debug.hwui.overdraw` | `show`/`false` | GPU 过度绘制可视化 |
| `debug.hwui.profile` | `true`/`visual_bars` | GPU 渲染性能分析 |
| `debug.hwui.show_dirty_regions` | `true`/`false` | 高亮标记失效区域 |
| `debug.layout` | `true`/`false` | 显示布局边界 |
| `persist.logd.size` | 大小（例如 `16M`） | 默认日志缓冲区大小 |
| `persist.logd.size.<buffer>` | 大小 | 每个缓冲区的日志大小 |
| `debug.atrace.tags.enableflags` | 位掩码 | 强制启用 atrace 类别 |
| `persist.traced.enable` | `1`/`0` | 启用/禁用 Perfetto 守护进程 |
| `dalvik.vm.dex2oat-threads` | 整数 | DEX 编译线程数 |
| `debug.stagefright.omx_default_rank` | 整数 | 媒体编解码器选择 |

---
## 58.17 快速参考卡

### 开始数据收集

```bash
# Logcat (continuous)
adb logcat -v threadtime

# Perfetto (10-second system trace)
adb shell perfetto -o /data/misc/perfetto-traces/trace \
    -t 10s sched freq idle am wm gfx view

# simpleperf (CPU profile)
adb shell simpleperf record --app <pkg> --call-graph dwarf \
    --duration 10 -o /data/local/tmp/perf.data

# heapprofd (memory profile)
adb shell perfetto -c /data/local/tmp/heap.pbtxt \
    -o /data/misc/perfetto-traces/heap.perfetto-trace

# bugreport (full snapshot)
adb bugreport ./bugreport.zip

# dumpsys (service state)
adb shell dumpsys <service>

# Tombstone (after crash)
adb shell ls /data/tombstones/
```

### 分析结果

```bash
# Perfetto trace -> Perfetto UI
# Open ui.perfetto.dev, load trace file

# simpleperf -> report
simpleperf report -i perf.data -g

# simpleperf -> flame graph HTML
python simpleperf/scripts/report_html.py -i perf.data

# Tombstone -> symbolize
ndk-stack -sym path/to/symbols/ < tombstone_00

# bugreport -> Battery Historian
# Upload to bathist.ef.lc

# trace_processor -> SQL analysis
trace_processor_shell trace.perfetto-trace
```

### 紧急命令

```bash
# Process is hung - get Java traces
adb shell kill -3 <pid>
adb pull /data/anr/traces.txt

# Process is hung - get native backtrace
adb shell debuggerd -b <pid>

# System is slow - quick CPU check
adb shell top -n 1

# System is slow - quick memory check
adb shell cat /proc/meminfo

# System is slow - quick I/O check
adb shell cat /proc/diskstats

# App crashed - get tombstone
adb shell cat /data/tombstones/tombstone_00

# ANR occurred - get traces
adb pull /data/anr/ .
```

---
## 58.18 性能分析模块：通过主线模块为应用提供性能分析

Android 15 引入了「性能分析主线模块（Profiling Mainline Module）」（`com.android.profiling`），该模块将 Perfetto、heapprofd 和 simpleperf 封装在一个安全的、有速率限制的 API 背后，任何应用都可以在不具备 root 权限或特殊权限的情况下调用。本节将探讨该模块如何与本章前面介绍的调试工具集成。

由于该模块作为主线模块发布，性能分析子系统沿着自己的发布轨道演进，而非随平台版本更新。Android 17（`CINNAMON_BUN`，SDK 37）是一个重大版本：它添加了系统侧的「异常检测器（anomaly detector）」（第 58.19 节），将触发器类型从两种扩展到十二种（第 58.18.5 节），并增加了结果交付确认以及有效期已过结果文件的自动清理功能。所有这些新行为都通过 `packages/modules/Profiling/flags/flags.aconfig` 中的 aconfig 标志进行控制，因此模块的 OTA 更新无需平台发布即可启用功能。

### 58.18.1 动机

在性能分析模块出现之前，从生产设备收集系统跟踪或堆分析需要满足以下条件之一：

1. **Root 权限**（直接运行 `perfetto` 或 `heapprofd`），或
2. **在设备上启用开发者选项**，或
3. **通过 USB 连接 Android Studio**。

这些方法均不适用于生产环境中的崩溃调查。性能分析模块通过允许应用以编程方式请求性能分析来解决此问题，其结果会经过编辑，仅包含请求应用自身的数据。

### 58.18.2 集成架构

```mermaid
graph TB
    subgraph "App Process"
        APP["Application"]
        PM["ProfilingManager<br/>(android.os)"]
        RESULT["ProfilingResult<br/>(file path + status)"]
    end

    subgraph "Profiling Module (system_server)"
        PS["ProfilingService"]
        RL["RateLimiter"]
        CFG["Configs"]
        SESSION["TracingSession"]
    end

    subgraph "Perfetto Infrastructure"
        PERFETTO["perfetto CLI"]
        TRACED["traced<br/>(Perfetto daemon)"]
        PRODUCERS["Data Sources<br/>(ftrace, heapprofd,<br/>perf_events, java_hprof)"]
    end

    subgraph "Privacy Layer"
        REDACTOR["trace_redactor<br/>(APEX binary)"]
    end

    subgraph "Storage"
        TEMP["/data/misc/perfetto-traces/profiling/"]
        APPFILES["app/files/profiling/*.perfetto-trace"]
    end

    APP -->|"requestProfiling(TYPE, params)"| PM
    PM -->|Binder| PS
    PS --> RL
    RL -->|cost check| SESSION
    SESSION --> CFG
    CFG -->|"TraceConfig proto"| PERFETTO
    PERFETTO --> TRACED
    TRACED --> PRODUCERS
    PERFETTO -->|raw trace| TEMP
    TEMP --> REDACTOR
    REDACTOR -->|redacted trace| APPFILES
    PS -->|"sendResult(path)"| PM
    PM --> RESULT
    RESULT --> APP
```

### 58.18.3 ProfilingService 如何驱动 Perfetto

当 `ProfilingService` 收到 `requestProfiling()` 调用时，流程如下：

1. **速率限制检查** - `RateLimiter` 在系统和每个进程级别均使用基于成本的滑动窗口（按小时、按天、按周）。如果请求超出预算，回调将收到 `ERROR_FAILED_RATE_LIMIT_SYSTEM` 或 `ERROR_FAILED_RATE_LIMIT_PROCESS`。

2. **配置生成** - `Configs` 类构建一个针对请求类型定制的 Perfetto `TraceConfig` 协议缓冲区。从 `ProfilingManager` 类型到 Perfetto 数据源的映射关系如下：

   | ProfilingManager 类型 | Perfetto DataSourceConfig | 底层工具 |
   |-----------------------|--------------------------|-----------------|
   | `PROFILING_TYPE_SYSTEM_TRACE` | `FtraceConfig` + `ProcessStatsConfig` | `traced_probes` (ftrace) |
   | `PROFILING_TYPE_HEAP_PROFILE` | `HeapprofdConfig` | `heapprofd` |
   | `PROFILING_TYPE_STACK_SAMPLING` | `PerfEventConfig` | `traced_perf` (simpleperf 后端) |
   | `PROFILING_TYPE_JAVA_HEAP_DUMP` | `JavaHprofConfig` | ART hprof 生产者 |

3. **Perfetto 调用** - `ProfilingService` 将 `perfetto` 命令行工具作为子进程启动，并使用生成的配置。输出内容放置到 `/data/misc/perfetto-traces/profiling/`。

4. **会话监控** - `TracingSession` 对象跟踪状态机：

   ```
   REQUESTED -> PROFILING_STARTED -> PROFILING_FINISHED ->
   REDACTING -> REDACTION_FINISHED -> FILE_TRANSFER ->
   NOTIFIED_REQUESTER -> CLEANUP_COMPLETE
   ```

   服务会定期检查 Perfetto 进程是否已完成（每 `PROFILING_DEFAULT_RECHECK_DELAY_MS` = 5 秒）。

5. **跟踪数据编辑** - 对于系统跟踪，`trace_redactor` 二进制文件（捆绑在 APEX 中）会过滤原始跟踪，仅包含请求 UID 的数据。这会剥离属于其他进程的调度事件、内存映射等数据。

6. **文件传输** - 编辑后的文件通过 Binder 传递的 `ParcelFileDescriptor` 传输到应用的私有存储空间（`/data/data/<pkg>/files/profiling/`）。应用会收到一个包含文件路径的 `ProfilingResult`。

### 58.18.4 Perfetto 配置构建

`Configs` 类将高级参数转换为 Perfetto 协议缓冲区。每种性能分析类型都有通过 DeviceConfig 控制的边界：

**系统跟踪**（封装 ftrace + 进程统计）：

```java
// Source: packages/modules/Profiling/service/java/.../Configs.java
// Generated TraceConfig includes:

TraceConfig.Builder config = TraceConfig.newBuilder();
config.setDurationMs(durationMs);         // clamped to [min, max]

// Buffer 1: ftrace data (ring buffer)
config.addBuffers(bufferConfig);

// Data source 1: ftrace
DataSourceConfig.Builder ftraceDs = DataSourceConfig.newBuilder();
ftraceDs.setName("linux.ftrace");
FtraceConfig.Builder ftrace = FtraceConfig.newBuilder();
ftrace.addFtraceEvents("sched/sched_switch");
ftrace.addFtraceEvents("power/suspend_resume");
// ... more events

// Data source 2: process stats
DataSourceConfig.Builder procDs = DataSourceConfig.newBuilder();
procDs.setName("linux.process_stats");
```

**堆分析**（封装 heapprofd）：

```java
DataSourceConfig.Builder heapDs = DataSourceConfig.newBuilder();
heapDs.setName("android.heapprofd");
HeapprofdConfig.Builder heapprofd = HeapprofdConfig.newBuilder();
heapprofd.addProcessCmdline(packageName);
heapprofd.setSamplingIntervalBytes(samplingInterval);  // Poisson sampling
heapprofd.setBlockClient(false);
```

**栈采样**（封装 perf_events / simpleperf 后端）：

```java
DataSourceConfig.Builder perfDs = DataSourceConfig.newBuilder();
perfDs.setName("linux.perf");
PerfEventConfig.Builder perf = PerfEventConfig.newBuilder();
perf.setFrequency(frequencyHz);           // e.g. 100 Hz
perf.addTargetCmdline(packageName);
perf.setCallstackTimed(
    PerfEvents.Timebase.newBuilder()
        .setFrequency(frequencyHz)
        .build());
```

**Java 堆转储**（封装 ART hprof）：

```java
DataSourceConfig.Builder hprofDs = DataSourceConfig.newBuilder();
hprofDs.setName("android.java_hprof");
JavaHprofConfig.Builder hprof = JavaHprofConfig.newBuilder();
hprof.addProcessCmdline(packageName);
```

### 58.18.5 系统触发的性能分析

除了按需请求外，性能分析模块还支持「触发器（triggers）」——系统事件，这些事件会自动产生性能分析数据，而无需在事件发生时执行任何应用操作。

```mermaid
sequenceDiagram
    participant App as Application
    participant PM as ProfilingManager
    participant PS as ProfilingService
    participant BG as Background Trace (perfetto)

    Note over PS,BG: System maintains periodic background traces

    App->>PM: addProfilingTriggers([ANR, FULLY_DRAWN])
    PM->>PS: Store triggers for UID

    Note over App: ANR occurs

    PS->>PS: processTrigger(uid, ANR)
    PS->>BG: Clone trace snapshot
    BG-->>PS: Raw trace file
    PS->>PS: Redact trace
    PS->>PM: sendResult(redacted file)
    PM->>App: Consumer<ProfilingResult> callback
```

后台跟踪会定期运行（默认约 24 小时，抖动范围在 18 至 30 小时之间）。当触发器触发时，`ProfilingService` 会调用 `processTrigger()`，后者会对环形缓冲区进行快照。

触发器类型常量定义在 `packages/modules/Profiling/framework/java/android/os/ProfilingTrigger.java` 中。Android 15 提供了两个触发器（`APP_FULLY_DRAWN` 和 `ANR`）；Android 17 将集合扩展到十二个，其中较新的触发器通过 `packages/modules/Profiling/flags/flags.aconfig` 中的 aconfig 标志进行门控（例如 `profiling_trigger_oom`、`profiling_trigger_cold_start` 和 `profiling_trigger_kill_excessive_cpu_usage`）：

| 触发器 (`TRIGGER_TYPE_*`) | 值 | 触发时机 | 起始版本 |
|----------------------------|-------|---------------|-------|
| `APP_FULLY_DRAWN` | 1 | 冷启动后 `reportFullyDrawn()` 调用 | 15 |
| `ANR` | 2 | 检测到应用 ANR | 15 |
| `APP_REQUEST_RUNNING_TRACE` | 3 | 应用调用 `requestRunningSystemTrace()` | 17 |
| `KILL_FORCE_STOP` | 4 | 用户强制停止应用 | 17 |
| `KILL_RECENTS` | 5 | 用户从最近任务中滑动移除应用 | 17 |
| `KILL_TASK_MANAGER` | 6 | 用户从任务管理器中终止应用 | 17 |
| `OOM` | 7 | 应用被低内存杀手/OOM 终止 | 17 |
| `ANOMALY` | 8 | 异常检测器触发（见第 58.19 节） | 17 |
| `KILL_EXCESSIVE_CPU_USAGE` | 9 | 应用因过度使用 CPU 被终止 | 17 |
| `COLD_START` | 10 | 检测到冷启动 | 17 |
| `APP_COMPAT` | 11 | 应用兼容性变更应用于应用 | 17 |

（`TRIGGER_TYPE_NONE = 0` 是“非触发器发起”的标记。）
`ProfilingTrigger.isAppAddableTriggerType()` 决定应用可以自行注册哪些触发器，以及系统可以代表应用触发哪些触发器，并且该门控本身受标志控制。`ANOMALY` 触发器是连接 Android 17 中新增的异常检测器子系统的桥梁，详见第 58.19 节。

### 58.18.6 速率限制细节

`RateLimiter` 通过多层成本模型防止滥用：

```
// Source: packages/modules/Profiling/service/java/.../RateLimiter.java

// Default cost budgets:
System-wide:  20/hour,  50/day,  150/week
Per-process:  10/hour,  20/day,   30/week

// Cost per session:
App-initiated:       10 units
System-triggered:     5 units
```

速率限制器状态会持久化到磁盘（每 30 分钟一次），并在重启后保持。对于本地测试，可通过以下方式禁用：

```bash
# Disable rate limiting
adb shell device_config put profiling_testing rate_limiter.disabled true

# Set testing package for triggers (bypasses system rate limit)
adb shell device_config put profiling_testing \
    system_triggered_profiling.testing_package_name com.example.myapp

# Enable debug mode (retains temporary files for inspection)
adb shell device_config put profiling_testing \
    delete_temporary_results.disabled true
```

### 58.18.7 结果交付与排队结果

结果通过 Binder 回调交付。如果结果就绪时应用未运行（系统触发的性能分析常见情况），服务会**排队**该结果并重试交付：

- 最大重试次数：3（可通过 `DEFAULT_MAX_RESULT_REDELIVERY_COUNT` 配置）
- 最长保留时间：7 天（`QUEUED_RESULT_MAX_RETAINED_DURATION_MS`）
- 排队结果会持久化到磁盘作为协议缓冲区

当应用下次通过 `registerForAllProfilingResults()` 注册全局监听器时，会交付排队回调。

Android 17 通过两项改进收紧了此循环，两者均受标志保护：

- **交付确认**（`notify_result_delivered`）。在应用的回调消费了排队结果后，`ProfilingManager` 会回调服务（`mProfilingService.notifyResultDelivered(...)`，参见 `packages/modules/Profiling/framework/java/android/os/ProfilingManager.java`），以便服务知道结果确实已收到，从而停止重试并将其从队列中移除，而非仅依赖重试/保留上限。

- **旧文件清理**（`old_files_cleanup`）。已经交付的结果文件会在服务侧和应用侧进行垃圾回收，从而防止因触发器驱动的跟踪随日积月累而在应用的私有存储空间中泄漏磁盘空间。

### 58.18.8 实际使用模式

**模式 1：一次性系统跟踪**

```java
ProfilingManager pm = context.getSystemService(ProfilingManager.class);

// Use AndroidX wrappers for parameter construction (recommended)
Bundle params = new Bundle();  // or use androidx.core.os.Profiling helpers

pm.requestProfiling(
    ProfilingManager.PROFILING_TYPE_SYSTEM_TRACE,
    params,
    "my-startup-trace",           // tag for filename
    cancellationSignal,
    executor,
    result -> {
        if (result.getErrorCode() == ProfilingResult.ERROR_NONE) {
            File trace = new File(result.getResultFilePath());
            // Upload trace to your analytics backend
        }
    });
```

**模式 2：注册 ANR 和冷启动触发器**

```java
ProfilingManager pm = context.getSystemService(ProfilingManager.class);

// Register a global listener (survives individual requests)
pm.registerForAllProfilingResults(executor, result -> {
    Log.d(TAG, "Profiling result: " + result.getResultFilePath()
        + " trigger: " + result.getTriggerType());
    uploadTrace(result);
});

// Register triggers for automatic collection
List<ProfilingTrigger> triggers = List.of(
    new ProfilingTrigger.Builder(ProfilingTrigger.TRIGGER_TYPE_ANR).build(),
    new ProfilingTrigger.Builder(
        ProfilingTrigger.TRIGGER_TYPE_APP_FULLY_DRAWN).build()
);
pm.addProfilingTriggers(triggers);
```

**模式 3：针对内存调查的快速堆分析**

```java
pm.requestProfiling(
    ProfilingManager.PROFILING_TYPE_HEAP_PROFILE,
    params,
    "memory-leak-investigation",
    null,  // no cancellation
    executor,
    result -> {
        // Open in Perfetto UI: ui.perfetto.dev
        // or analyze with trace_processor
    });
```

### 58.18.9 与其他调试工具的集成

性能分析模块对本章前面介绍的工具进行了补充：

| 场景 | 工具 | 性能分析模块角色 |
|----------|---------|---------------------|
| 生产环境的 ANR 调查 | Perfetto + trace_processor | 通过触发器在 ANR 时自动捕获系统跟踪 |
| 启动性能回归 | Perfetto | 在 `reportFullyDrawn()` 时自动捕获跟踪 |
| 内存泄漏分类 | heapprofd | 提供安全、有速率限制的堆分析 API |
| CPU 热点识别 | simpleperf | 通过 `PROFILING_TYPE_STACK_SAMPLING` 暴露栈采样 |
| Java 内存分析 | ART hprof | 通过 `PROFILING_TYPE_JAVA_HEAP_DUMP` 暴露堆转储 |

与直接使用底层工具相比，关键优势在于性能分析模块处理了以下方面：

- **隐私**：跟踪数据编辑确保应用只能看到自己的数据。
- **速率限制**：防止失控的性能分析影响设备性能。
- **交付**：结果通过 Binder 回调放置到应用的私有存储空间中。
- **持久性**：系统触发的结果会被排队并稍后交付。

### 58.18.10 关键源码路径

| 组件 | 路径 |
|-----------|------|
| ProfilingManager | `packages/modules/Profiling/framework/java/android/os/ProfilingManager.java` |
| ProfilingResult | `packages/modules/Profiling/framework/java/android/os/ProfilingResult.java` |
| ProfilingTrigger | `packages/modules/Profiling/framework/java/android/os/ProfilingTrigger.java` |
| ProfilingService | `packages/modules/Profiling/service/java/com/android/os/profiling/ProfilingService.java` |
| Configs (Perfetto 配置生成) | `packages/modules/Profiling/service/java/com/android/os/profiling/Configs.java` |
| RateLimiter | `packages/modules/Profiling/service/java/com/android/os/profiling/RateLimiter.java` |
| TracingSession | `packages/modules/Profiling/service/java/com/android/os/profiling/TracingSession.java` |
| IProfilingService.aidl | `packages/modules/Profiling/aidl/android/os/IProfilingService.aidl` |
| APEX 配置 | `packages/modules/Profiling/apex/Android.bp` |
| AnomalyDetectorService | `packages/modules/Profiling/anomaly-detector/service/java/.../AnomalyDetectorService.java` |

---
## 58.19 异常检测器（Anomaly Detector）

Android 17 为性能分析（Profiling）模块增加了第二个支柱：设备端**异常检测器**。`ProfilingManager` 基于拉取（pull-based，应用请求跟踪），而异常检测器基于推送（push-based）：特权控制器（privileged controller）安装描述异常行为的*规则*（rules），系统持续监控信号是否符合这些条件，当规则匹配时，会触发一个 `AnomalyReport`，该报告可通过性能分析（Profiling）管道自动捕获 Perfetto 跟踪。代码位于自己的目录 `packages/modules/Profiling/anomaly-detector/`，并随同一个 `com.android.profiling` APEX 发布。

### 58.19.1 平台中的检测器（Detector）为何存在

其核心问题是“静默损害设备的应用”：一个后台进程频繁调用 `system_server` 的 binder 接口，泄漏内存直至触发运行时限制，或以其他方式降低系统性能但从不崩溃。事后从 bugreport 中捕获这些问题速度缓慢，而要求每个应用自行检测则不具可扩展性。异常检测器让平台（或 OEM 的特权系统应用）一次性声明条件，然后系统既*检测*它又*响应*它——标准的响应是“在异常发生时刻捕获跟踪”，使用与第 58.18 节相同的经过脱敏和限速的性能分析管道。

### 58.19.2 规则（Rule）API

公开接口是 `AnomalyDetectorManager`（`packages/modules/Profiling/anomaly-detector/framework/java/android/os/profiling/anomaly/AnomalyDetectorManager.java`），一个通过 `Context.ANOMALY_DETECTOR_SERVICE`（`"anomaly_detector"`）注册的 `@SystemApi` 系统服务，并由 `anomaly_detector_core_c` aconfig 标志控制。它暴露一个主要调用：

```java
// AnomalyDetectorManager (SystemApi, PRIVILEGED_APPS, requires
// CONFIGURE_ANOMALY_DETECTOR, @RequiresApi(37))
public void setAnomalyDetectorRules(@NonNull Set<Rule> rules);
```

API 合同中内置的重要属性：

- **每个设备一个控制器。** 仅允许一个特权应用设置规则；第二个调用者会被拒绝。这保证了检测器不会成为竞争策略的混战。

- **替换，而非合并。** 每次调用替换完整的规则集，空集则完全禁用检测。

- **权限保护。** 调用者需要签名/特权级 `CONFIGURE_ANOMALY_DETECTOR` 权限。

一个 `Rule`（`packages/modules/Profiling/anomaly-detector/framework/java/android/os/profiling/anomaly/Rule.java`）由一个名称和一个*条件*（condition）构成。Android 17 提供一种条件类型：`CONDITION_TYPE_BINDER_SPAM`，通过一个 bundle 参数化，键包括 `BUNDLE_KEY_CONDITION_BINDER_SPAM_INTERFACE_NAME`、`..._METHOD_NAME`、`..._CALL_LIMIT` 和 `..._BINDER_CALL_INTERVAL_MILLIS`——换言之，“在此时间间隔内对该接口/方法的调用超过 N 次即为异常”。规则通过 `IAnomalyDetectorService.setRules()` 以 `RuleParcel` 对象跨 binder 边界传递给服务。

### 58.19.3 检测器架构

内部检测器是一个由三个可插拔角色组成的小型管道，每个角色都有各自的注册表，以便在不触及核心的情况下添加新的信号源、检测器和响应方式：

```mermaid
graph LR
    subgraph "Privileged Controller App"
        CTRL["AnomalyDetectorManager.setAnomalyDetectorRules(rules)"]
    end

    subgraph "AnomalyDetectorService (system_server side of APEX)"
        SVC["AnomalyDetectorService"]
        COLL["SignalCollector<br/>(BinderSpam)"]
        DET["AnomalyDetector<br/>(BinderSpamAnomalyDetector)"]
        REP["AnomalyReport"]
        HREG["AnomalyHandlerRegistry"]
        PH["ProfileAnomalyHandler"]
        LH["LogAnomalyHandler"]
    end

    subgraph "Reaction"
        PROF["ProfilingService<br/>(TRIGGER_TYPE_ANOMALY)"]
        LOGCAT["logcat"]
    end

    CTRL -->|"setRules (RuleParcel)"| SVC
    SVC --> COLL
    COLL -->|"SignalCollectorData"| DET
    DET -->|"match"| REP
    REP --> HREG
    HREG --> PH
    HREG --> LH
    PH -->|"capture trace"| PROF
    LH -->|"record"| LOGCAT
```

三个角色，均位于 `packages/modules/Profiling/anomaly-detector/service/java/com/android/os/profiling/anomaly/`：

| 角色 | 类型 | 示例 | 功能 |
|------|------|---------|--------------|
| 信号收集器（Signal collector） | `collector/SignalCollector.java` | `collector/binder/BinderSpamConfig.java` + `BinderSpamData.java` | 订阅原始信号（此处为每个接口的 binder 调用计数），并将 `SignalCollectorData` 提供给检测器 |
| 检测器（Detector） | `core/AnomalyDetector.java` | `detector/BinderSpamAnomalyDetector.java` | 针对活动规则评估收集的数据，当条件触发时发出 `AnomalyReport` |
| 处理器（Handler） | `core/AnomalyHandler.java` | `handler/ProfileAnomalyHandler.java`、`handler/LogAnomalyHandler.java` | 响应报告——捕获性能分析（Profiling）跟踪，或写入结构化日志条目 |

`BinderSpamAnomalyDetector` 支持多条规则，并在决定某个进程滥用之前汇总跨 binder 事务的调用数据，这样单个嘈杂的方法不会产生报告风暴。

### 58.19.4 从报告到跟踪

回到本章的其余部分的连接点是 `ProfileAnomalyHandler`。当检测器引发一个 `AnomalyReport` 时，处理器请求性能分析（Profiling）管道捕获一个标记为 `TRIGGER_TYPE_ANOMALY`（`ProfilingTrigger` 中的值 8，第 58.18.5 节）的跟踪。该跟踪通过与其他系统触发的性能分析相同的机制：由 `traced` 收集，由 `trace_redactor` 脱敏（只保留违规进程的数据），经过限速，并传递给注册的监听器。`ProfilingSessionHelper`（`.../anomaly/handler/ProfilingSessionHelper.java`）将检测器的报告桥接至 Profiling 会话，并将突出异常元数据（通过 `PerfettoMetadata` 工具）打包到结果中，以便消费工具可以直接跳转到异常窗口。

实际效果：特权监控应用可以一次性安装一个 binder 滥用规则，此后每个违规的后台应用都会在行为异常的时刻产生一个经过脱敏的 Perfetto 跟踪，监控应用无需轮询、附加分析器或预知哪个应用会异常。

### 58.19.5 检查检测器

该服务附带一个 shell 命令处理器（`.../anomaly/service/java/.../AnomalyDetectorShellCommandHandler.java`）和一个用于检查当前活动规则的 dumpsys 钩子，这是确认控制器规则生效的最快方式：

```bash
# Show the active anomaly-detection rules
adb shell dumpsys anomaly_detector
```

| 组件 | 路径 |
|-----------|------|
| AnomalyDetectorManager (SystemApi) | `packages/modules/Profiling/anomaly-detector/framework/java/android/os/profiling/anomaly/AnomalyDetectorManager.java` |
| Rule | `packages/modules/Profiling/anomaly-detector/framework/java/android/os/profiling/anomaly/Rule.java` |
| IAnomalyDetectorService.aidl | `packages/modules/Profiling/anomaly-detector/aidl/android/os/profiling/anomaly/IAnomalyDetectorService.aidl` |
| AnomalyDetectorService | `packages/modules/Profiling/anomaly-detector/service/java/com/android/os/profiling/anomaly/AnomalyDetectorService.java` |
| BinderSpamAnomalyDetector | `packages/modules/Profiling/anomaly-detector/service/java/com/android/os/profiling/anomaly/detector/BinderSpamAnomalyDetector.java` |
| ProfileAnomalyHandler | `packages/modules/Profiling/anomaly-detector/service/java/com/android/os/profiling/anomaly/handler/ProfileAnomalyHandler.java` |
| AnomalyRules.proto | `packages/modules/Profiling/anomaly-detector/proto/com/android/server/anomaly/AnomalyRules.proto` |
## 58.20 UprobeStats：动态插桩（Dynamic Instrumentation）

在 Android 17 中成熟的另一个与性能分析（Profiling）相关的主线（Mainline）模块是 **UprobeStats**（`com.android.uprobestats`），位于 `packages/modules/UprobeStats/`。它提供了*动态插桩（dynamic instrumentation）*：通过内核的 **uprobes** 与 **eBPF**，对用户空间进程（特别是 `system_server`）进行服务端可配置的探测，无需修改或重新编译目标二进制文件即可观察函数调用。平台正是利用此机制收集罕见或难以插桩的代码路径上的全舰队（fleet-wide）统计数据；在 17 版本中，它新增了一个 Binder 事务探针（binder-transaction probe）和一个面向应用的事件投递 API（app-facing event-delivery API）。

### 58.20.1 Uprobe 如何变成统计数据

一个 UprobeStats *任务（task）* 指定了目标进程、一个或多个 **探针（probes）**（一个 BPF 程序及要附加的函数偏移量）以及输出目标。守护进程解析目标二进制文件中的函数偏移量，通过 uprobe 在这些地址上附加 BPF 程序；每次命中函数时，BPF 程序会向环形缓冲区（ring buffer）写入一条记录。守护进程排出环形缓冲区，并将每条记录以原子（atom）形式转发给 **statsd**，或发送给已注册的监听器（listener）。

```mermaid
graph TB
    subgraph "Configuration"
        CFG["UprobestatsConfig<br/>(config.proto: tasks, probes, targets)"]
    end

    subgraph "uprobestats daemon (Rust)"
        DAEMON["uprobestats.rs"]
        OFFS["offsets.rs<br/>(resolve symbol -> file offset)"]
        LOADER["uprobestatsbpfload<br/>(BPF loader)"]
    end

    subgraph "Kernel"
        UPROBE["uprobe at target offset"]
        BPF["BPF program + ring buffer"]
    end

    subgraph "Target Process"
        FN["Instrumented function"]
    end

    subgraph "Output"
        STATSD["statsd atom"]
        BRIDGE["UprobeStatsBridgeService<br/>-> DynamicInstrumentationEventService"]
    end

    CFG --> DAEMON
    DAEMON --> OFFS
    DAEMON --> LOADER
    LOADER --> BPF
    OFFS --> UPROBE
    FN -.->|"hit"| UPROBE
    UPROBE --> BPF
    BPF -->|"record"| DAEMON
    DAEMON --> STATSD
    DAEMON --> BRIDGE
```

模块的目录结构反映了这一流程：`config/` 定义了 `UprobestatsConfig`（`config.proto`）；`bpf_progs/` 存放 BPF 程序源文件；`bpfloader/` 是 `uprobestatsbpfload`，即模块自有的 BPF 加载器（APEX 必须附带自己的加载器）；`daemon/` 是 Rust 编写的用户空间守护进程（`daemon/uprobestats.rs` 和 `daemon/android/` 辅助代码），按照其 README 的说法，它承担了“模块的大部分逻辑”。

### 58.20.2 Android 17 的新增内容

在 17 版本中有三处变更，所有这些都体现在模块的提交历史及其当前的 API 面（API surface）中：

- **Binder 事务探针**。`config.proto` 新增了 `BinderTransactionFilter`，BPF/处理端学会了捕获 Binder 接口/方法调用，并将 Binder 事务事件写入 statsd。这与异常检测器（anomaly detector）的 Binder 垃圾规则（binder-spam rule）所消费的原始信号概念相同，但此处它是一个可配置的全舰队统计数据。

- **面向应用的事件 API**。Android 17（`CINNAMON_BUN`，SDK 37）新增了 `dynamic_instrumentation` 系统服务和一个 `@SystemApi` 的 `DynamicInstrumentationEventService`（`packages/modules/UprobeStats/framework/java/android/service/uprobestats/DynamicInstrumentationEventService.java`），受 `DYNAMIC_INSTRUMENTATION` 权限保护，特权应用可以扩展它以接收 `DynamicInstrumentationEvent`。事件通过一个重命名的桥接服务 `UprobeStatsBridgeService`/`UprobeStatsBridgeServiceImpl`（原 "uprobestats_service"）进行传递，该服务会批量处理事件，并且仅在 SDK 级别为 37 及以上时运行（`@RequiresApi(Build.VERSION_CODES.CINNAMON_BUN)`）。

- **加固的错误报告**。BPF 附加/加载路径现在返回细粒度的错误代码（`UprobeStatsError` 类型），在附加前先排空环形缓冲区，并持久化环形缓冲区的句柄以避免重复事件——这些可靠性工作对于将数据输入生产统计至关重要。

### 58.20.3 与其他工具的关系

UprobeStats 并非开发者像使用 simpleperf 或 Perfetto 那样指向自己应用的调试工具——它是一种平台插桩工具，由系统配置，向 statsd（以及现在的特权事件监听器）提供数据。它与本章介绍的其他工具有着不同层级上的互补关系：

| 工具 | 粒度 | 驱动者 | 典型输出 |
|------|------|--------|----------|
| simpleperf / Perfetto | 会话的采样/追踪（Sampling / tracing） | 开发者或性能分析模块（Profiling module） | perf.data / trace 文件 |
| UprobeStats | 选定函数上的精确每次调用计数（Exact per-call counts） | 平台（服务器配置） | statsd 原子 / 动态插桩事件 |
| 异常检测器（Anomaly detector） | 连续规则评估 | 特权控制器 | AnomalyReport -> 脱敏 trace |

| 组件 | 路径 |
|------|------|
| 模块 README | `packages/modules/UprobeStats/README.md` |
| 配置模式 | `packages/modules/UprobeStats/config/config.proto` |
| 守护进程（Rust） | `packages/modules/UprobeStats/daemon/uprobestats.rs` |
| BPF 加载器 | `packages/modules/UprobeStats/bpfloader/` |
| DynamicInstrumentationEventService（SystemApi） | `packages/modules/UprobeStats/framework/java/android/service/uprobestats/DynamicInstrumentationEventService.java` |
| 桥接服务 | `packages/modules/UprobeStats/service/java/com/android/uprobestats/UprobeStatsBridgeServiceImpl.java` |
| 桥接 AIDL | `packages/modules/UprobeStats/service/aidl/com/android/uprobestats/IUprobeStatsBridgeService.aidl` |

---
## 58.21 dmesgd：内核日志到 DropBox 的桥接

`dmesgd`（路径 `system/dmesgd/`）是一个小型原生守护进程（几百行 C++ 代码），它将内核环形缓冲区桥接到与墓碑文件（tombstones）和应用无响应（ANR）相同的崩溃报告管道中。启动时，它运行 `popen("dmesg", "r")` 并将每一行输入到 `DmesgParser`（`system/dmesgd/dmesg_parser.h`）中，该解析器识别内核的 `WARNING`/`ERROR` 节，剥离敏感数据（如 64 位地址），并组装一个带标题和报告类型的逐故障报告。报告就绪后，`dmesgd` 将其发布到 `DropBoxManager`（`system/dmesgd/dmesgd.cpp` 包含 `<android/os/DropBoxManager.h>` 并调用 `addText()`），标签为 `SYSTEM_<type>_ERROR_REPORT` 之类，这正是 `dumpstate` 构建 bug 报告时抓取的标签空间（见第 58.8 节）。为避免跨启动的重复垃圾信息，它会将报告标题记录在 `/data/misc/dmesgd/sent_reports.txt` 中，并限制每次运行的报告数量。该路径的内核端——消息如何到达 `dmesg` 环形缓冲区以及如何通过 `pstore` 在重启后持久化——在第 5 章中介绍。
## 58.22 liburingutils：io_uring 套接字辅助工具

`liburingutils`（`system/liburingutils/`）是对外部 `liburing` 库的一个轻量封装，对外暴露一个辅助类 `IOUringSocketHandler`（`system/liburingutils/include/IOUringSocketHandler/IOUringSocketHandler.h`），用于通过 io_uring 的多触发（multishot）`recvmsg` 从套接字接收数据报。`logd` 的 `LogListener` 在其 `uring_listener_` 成员（第 58.2.5 节）中持有该类，以实现高吞吐量的日志记录读取；该库也被打包到 statsd APEX（`system/liburingutils/Android.bp`）中，以支持同样的异步、批量套接字接收模式。
## 58.23 新的 Traceur Trace 类别

Traceur（`packages/apps/Traceur/`）是系统跟踪界面，在 Android 17 中添加了两个可切换的 Perfetto 类别，两者都在 `packages/apps/Traceur/src_common/com/android/traceur/PerfettoUtils.java` 中定义，其用户可见标签在 `TraceUtils.java` 中。`wattson` 类别（“Wattson 功率估算”）为设备上的功耗模型提供数据：它启用 `linux.sys_stats` 数据源以定期采集 cpufreq 和 cpuidle 样本，以及一组 `linux.ftrace` 事件，包括 `power/cpu_frequency`、`power/cpu_idle`、`power/suspend_resume`、`sched/sched_switch` 和 `cpuhp/*` 热插拔跟踪点。`mq` 类别（“消息队列跟踪”）打开一个作用域为 `mq` 类别的 `track_event` 数据源，捕获 Looper 和 `MessageQueue` 分发。

---
## 58.24 设备诊断（DeviceDiagnostics）：设备端硬件健康检测

本章此前介绍的工具均用于检查软件状态。设备诊断（DeviceDiagnostics，位于 `packages/apps/DeviceDiagnostics/`，包名 `com.android.devicediagnostics`）则用于检查硬件本身。它是「**系统 > 重置选项 > 设备诊断**」背后的应用：设置（Settings）偏好设置会启动其 `MainActivity`，用户可在此运行组件检查并生成设备物理状况的签名报告。该应用面向翻新和以旧换新场景：它回答的是「这块屏幕、电池和存储是否仍正常，以及设备真伪」而非「这个应用为什么慢」。

### 58.24.1 两个入口路径

`MainActivity`（一个 `CollapsingToolbarBaseActivity`，渲染 `res/xml/preferences_main.xml`）提供两个顶级路径：

- **组件健康**（`DiagnosticsActivity`，`diagnostics_landing.xml`）运行设备端检查：手动**屏幕测试**和**触控测试**（`evaluated/ScreenTest*` 和 `TouchTest*` 活动引导用户完成全屏图案和触控网格），以及只读的**电池**和**存储**详情界面（`BatteryActivity`、`StorageActivity`）。
- **评估模式**（`EvaluationModeActivity`）是用于设备以旧换新评级时经认证的双设备流程。它通过蓝牙配对并在被测设备与可信验证设备（`trusted/` 活动）之间交换二维码，且仅在蓝牙启用时提供。

### 58.24.2 设备报告（DeviceReport）与密钥认证（Key Attestation）

应用收集的硬件信息由 `DeviceDiagnosticsLib/src/main/java/com/android/devicediagnostics/evaluated/` 中的辅助类（电池、存储、摄像头、铰链、传感器、屏幕、锁、产品）汇总为单个 `DeviceReport` protobuf，定义在 `DeviceDiagnosticsLib/src/main/proto/diagnostics.proto` 中。该报告包含买家关心的字段：电池 `cycle_count` 和 `state_of_health`、存储 `useful_lifetime_remaining`、铰链折叠次数、湿度入侵传感器状态、恢复出厂设置保护状态，以及屏幕/触控测试结果。

为使报告可信，其中嵌入了来自设备密钥库（keystore）的**密钥认证**证书链。`AttestationController` 将认证记录（带有调用者提供的挑战码）发送给验证器，验证器将其解析为 `ParsedAttestationRecord` 并通过网络验证链；自检时网络步骤可软失败（软失败），但评级设备必须通过验证。这使得远程方能够信任该报告来自真实、未 root 的硬件，而非伪造的应用。

```mermaid
graph TB
    MAIN["MainActivity<br/>(preferences_main)"]
    DIAG["DiagnosticsActivity<br/>(component health)"]
    EVAL["EvaluationModeActivity<br/>(trade-in / trusted)"]
    TESTS["evaluated/* tests<br/>(screen, touch, battery,<br/>storage, sensors, hinge)"]
    REPORT["DeviceReport protobuf<br/>(diagnostics.proto)"]
    ATT["AttestationController<br/>(key attestation + verify)"]
    CP["Content providers<br/>(GetStatus / Evaluate / TradeInMode)"]

    MAIN --> DIAG
    MAIN --> EVAL
    DIAG --> TESTS
    EVAL --> TESTS
    TESTS --> REPORT
    REPORT --> ATT
    REPORT --> CP
```

### 58.24.3 以旧换新模式与特权接口

三个导出的内容提供者（Content Provider）将报告和以旧换新工作流暴露给特权调用者而非普通应用。`GetStatusContentProvider` 以单行游标形式返回组装好的 `DeviceReport`，由 `DeviceReportJsonFormatter` 转为 JSON，并通过 `READ_PRIVILEGED_PHONE_STATE` 权限保护。`EvaluateContentProvider` 和 `TradeInModeTestingContentProvider` 驱动评估流程，并通过 `ENTER_TRADE_IN_MODE` 权限保护。

以旧换新模式本身位于独立的 `tradeinmode/` 组件中：一个 `tradeinmode` Java 命令行工具（一个 `java_binary`，其 `main_class` 为 `com.android.devicediagnostics.commands.Commands`）加上一个 `AttestationCli`，通过系统属性 `persist.adb.tradeinmode` 控制。附带的 `tradeinmode.rc` 并不会启动该命令；它根据该属性控制 `adbd`，在非可调试构建中当 `persist.adb.tradeinmode` 为 `-1` 时停止 `adbd`，使设备无法回退到普通 shell。它允许设备进入受限状态，在这种状态下自助服务终端（kiosk）或合作伙伴可以通过 adb 读取经过认证的诊断报告，而无需解锁设备。大部分 UI 和收集逻辑被构建为可复用的 `DeviceDiagnosticsLib` Android 库，`app/` 和 `tradeinmode/` 是最终的发布产物。

| 组件 | 路径 |
|-----------|------|
| 应用入口/着陆页 | `packages/apps/DeviceDiagnostics/DeviceDiagnosticsLib/src/main/java/com/android/devicediagnostics/MainActivity.kt` |
| 组件健康着陆页 | `.../DiagnosticsActivity.kt`、`res/xml/diagnostics_landing.xml` |
| 硬件收集器 | `.../evaluated/`（BatteryUtilities、StorageUtilities、CameraUtilities、HingeUtilities、SensorUtilities、ScreenUtilities、LockUtilities） |
| 报告模式 | `.../proto/diagnostics.proto` |
| 认证 | `.../AttestationController.kt`、`.../trusted/` |
| 特权提供者 | `.../GetStatusContentProvider.kt`、`.../EvaluateContentProvider.kt`、`.../TradeInModeTestingContentProvider.kt` |
| 以旧换新命令 | `packages/apps/DeviceDiagnostics/tradeinmode/` |

---
## 58.25 动手实践：调试真实性能问题

本节将针对一个实际性能问题——列表滚动时出现卡顿（jank，即掉帧）的应用程序，逐步展示完整的调试工作流程。

### 58.25.1 问题陈述

用户反馈，基于 RecyclerView 的应用在快速滚动时出现卡顿。该应用展示一个包含图片和文本的列表。卡顿可在 Pixel 设备上复现。

### 58.25.2 步骤 1：使用 gfxinfo 确认问题

```bash
# Reset frame stats
adb shell dumpsys gfxinfo com.example.myapp reset

# Reproduce the scroll gesture

# Collect frame timing data
adb shell dumpsys gfxinfo com.example.myapp
```

**预期输出（摘要）：**

```
Total frames rendered: 523
Janky frames: 87 (16.63%)
50th percentile: 8ms
90th percentile: 22ms
95th percentile: 35ms
99th percentile: 52ms

HISTOGRAM:
  5ms=234  6ms=89  7ms=45  8ms=32  ...  32ms=15  64ms=5
```

16.63% 的卡顿率确认了问题。要实现流畅的 60fps 滚动，帧渲染必须控制在 16.67ms 内完成。

### 58.25.3 步骤 2：抓取 Perfetto 系统跟踪

```bash
# Create trace config
cat > /tmp/scroll_trace.pbtxt << 'EOF'
buffers {
    size_kb: 131072
    fill_policy: RING_BUFFER
}
data_sources {
    config {
        name: "linux.ftrace"
        ftrace_config {
            ftrace_events: "sched/sched_switch"
            ftrace_events: "sched/sched_waking"
            ftrace_events: "sched/sched_blocked_reason"
            ftrace_events: "power/cpu_frequency"
            ftrace_events: "power/cpu_idle"
            atrace_categories: "gfx"
            atrace_categories: "view"
            atrace_categories: "wm"
            atrace_categories: "am"
            atrace_categories: "input"
            atrace_categories: "res"
            atrace_categories: "dalvik"
            atrace_apps: "com.example.myapp"
        }
    }
}
data_sources {
    config {
        name: "linux.process_stats"
        process_stats_config {
            scan_all_processes_on_start: true
            proc_stats_poll_ms: 100
        }
    }
}
duration_ms: 15000
EOF

# Push config and start trace
adb push /tmp/scroll_trace.pbtxt /data/local/tmp/
adb shell perfetto -c /data/local/tmp/scroll_trace.pbtxt \
    -o /data/misc/perfetto-traces/scroll_trace.perfetto-trace &

# Reproduce the scroll gesture during the 15-second window
# ...

# Pull the trace
adb pull /data/misc/perfetto-traces/scroll_trace.perfetto-trace .
```

### 58.25.4 步骤 3：在 Perfetto UI 中分析

在 `ui.perfetto.dev` 或 Android Studio 内嵌的 Perfetto 中打开跟踪文件。

**需要关注的内容：**

```mermaid
flowchart TD
    A["Open trace in Perfetto UI"] --> B["Find the app's main thread"]
    B --> C["Locate long frames (>16ms)"]
    C --> D{"What's the main thread doing?"}

    D -- "Long slice in Choreographer#doFrame" --> E["Check sub-slices"]
    E --> F{"Which phase is slow?"}
    F -- "input" --> G["Input handling is slow"]
    F -- "animation" --> H["Animation callback is slow"]
    F -- "traversal (measure/layout/draw)" --> I["View hierarchy work"]
    F -- "RenderThread > draw" --> J["GPU-bound rendering"]

    D -- "Blocked on binder" --> K["Check which service<br/>is blocking"]
    D -- "Blocked on lock" --> L["Contention with<br/>background thread"]
    D -- "GC pause" --> M["Memory pressure"]

    I --> N["Check onBindViewHolder duration"]
    N --> O{"Why is bind slow?"}
    O -- "Image loading" --> P["Load images asynchronously"]
    O -- "Layout inflation" --> Q["Use ViewHolder pattern correctly"]
    O -- "Complex layout" --> R["Simplify layout hierarchy"]
```

### 58.25.5 步骤 4：对热路径进行 CPU 剖析

Perfetto 跟踪显示，某些帧的 `onBindViewHolder` 耗时 25ms。我们使用 simpleperf 来理解原因：

```bash
# Record with call graph while scrolling
adb shell simpleperf record \
    --app com.example.myapp \
    --call-graph dwarf \
    --duration 10 \
    -o /data/local/tmp/perf.data

# Pull and report
adb pull /data/local/tmp/perf.data .
simpleperf report -i perf.data -g --sort comm,dso,symbol
```

**示例输出：**

```
Overhead  Command     Shared Object       Symbol
35.2%     RenderThread libhwui.so         SkImage::makeTextureImage()
22.1%     main        libjpeg-turbo.so   jpeg_decompress()
18.3%     main        libmyapp.so        ImageLoader::decode()
 8.7%     main        libart.so          art::gc::Heap::ConcurrentCopying
 5.2%     main        libc.so            memcpy
```

CPU 剖析结果显示，在视图绑定期间，主线程发生了同步的 JPEG 解压缩（`jpeg_decompress()`）。

### 58.25.6 步骤 5：检查内存问题

跟踪中的 GC 活动暗示存在内存压力。我们来剖析内存分配情况：

```bash
# Use heapprofd to track allocations during scrolling
cat > /tmp/heap_config.pbtxt << 'EOF'
buffers { size_kb: 65536 }
data_sources {
    config {
        name: "android.heapprofd"
        heapprofd_config {
            sampling_interval_bytes: 4096
            process_cmdline: "com.example.myapp"
            shmem_size_bytes: 8388608
        }
    }
}
duration_ms: 10000
EOF

adb push /tmp/heap_config.pbtxt /data/local/tmp/
adb shell perfetto -c /data/local/tmp/heap_config.pbtxt \
    -o /data/misc/perfetto-traces/heap.perfetto-trace

# Reproduce scrolling

adb pull /data/misc/perfetto-traces/heap.perfetto-trace .
```

使用 trace_processor 进行分析：

```sql
SELECT
    SUM(size) as total_bytes,
    COUNT(*) as alloc_count,
    frame_name
FROM heap_profile_allocation
JOIN stack_profile_frame ON frame_id = stack_profile_frame.id
WHERE size > 0
GROUP BY frame_name
ORDER BY total_bytes DESC
LIMIT 10;
```

**预期发现**：每次滚动事件中，位图解码都会产生巨大的内存分配。

### 58.25.7 步骤 6：通过 dumpsys meminfo 验证

```bash
# Before scrolling
adb shell dumpsys meminfo com.example.myapp > meminfo_before.txt

# Scroll vigorously for 30 seconds

# After scrolling
adb shell dumpsys meminfo com.example.myapp > meminfo_after.txt

# Compare
diff meminfo_before.txt meminfo_after.txt
```

**需要对比的关键指标：**

```
                   Before    After     Delta
Java Heap:          12,345    18,567    +6,222 KB
Native Heap:        8,901     15,432    +6,531 KB
Graphics:           4,567     4,567         0 KB
Total PSS:         35,678    48,321   +12,643 KB
```

滚动期间，Java 堆和 Native 堆都显著增长，证实了图片被解码但未被正确缓存。

### 58.25.8 步骤 7：根本原因与修复

调试工作流程揭示了以下信息：

1. **根本原因**：在 `onBindViewHolder` 期间，主线程对 JPEG 图片进行解码，且未使用任何图片缓存。

2. **促成因素**：
   - 每次滚动事件都会触发新的解码操作。
   - 解码后的位图未被缓存，导致重复的内存分配/GC 周期。
   - GC 停顿加剧了渲染延迟。

**修复策略：**

```mermaid
flowchart LR
    A["Current: Sync decode on main thread"]
    B["Fix 1: Async decode on background thread"]
    C["Fix 2: Add LRU image cache"]
    D["Fix 3: Use thumbnail for scroll, full res on stop"]
    E["Result: <2ms bind time, 0% jank"]

    A --> B
    B --> C
    C --> D
    D --> E
```

### 58.25.9 步骤 8：验证修复

实施修复后，重新运行相同的测量：

```bash
# Re-collect gfxinfo
adb shell dumpsys gfxinfo com.example.myapp reset
# Scroll...
adb shell dumpsys gfxinfo com.example.myapp

# Expected:
# Total frames rendered: 510
# Janky frames: 3 (0.59%)
# 90th percentile: 10ms
```

```bash
# Re-run Perfetto trace to confirm
adb shell perfetto -c /data/local/tmp/scroll_trace.pbtxt \
    -o /data/misc/perfetto-traces/scroll_fixed.perfetto-trace
```

Perfetto 跟踪应显示：
- `onBindViewHolder` 在 < 2ms 内完成
- 滚动期间无 GC 停顿
- 流畅的 Choreographer 帧节奏

### 58.25.10 调试检查清单

调试性能问题时请使用此清单：

```
[ ] Identify symptom (jank, ANR, slow startup, memory growth)
[ ] Quantify with dumpsys gfxinfo / Perfetto metrics
[ ] Capture system trace (Perfetto) to identify which thread/phase is slow
[ ] CPU profile (simpleperf) the hot functions
[ ] Memory profile (heapprofd) if GC or allocation-related
[ ] Check service state (dumpsys) for relevant subsystems
[ ] Identify root cause
[ ] Implement fix
[ ] Re-measure to verify improvement
[ ] Document findings
```

---
## 总结

Android 的调试和性能分析工具集非常全面，且与平台深度集成。本章的关键要点如下：

1. **logd**（`system/logging/logd/`）提供了基础日志基础设施。其 `LogBuffer` 抽象、每 UID 统计（per-UID statistics）和修剪算法（pruning algorithms）确保日志数据既可获取又有边界。`LogListener` 类使用 io_uring 实现高吞吐量摄入，而 `LogReaderThread` 提供每客户端过滤和尾部支持。

2. **Perfetto**（`external/perfetto/`）是系统级的跟踪平台。其采用共享内存缓冲区的生产者-消费者架构（producer-consumer architecture）能够以低开销从数十个数据源收集数据。基于 SQL 的 `trace_processor` 提供了强大的分析能力，而 Web UI 使跟踪结果可视化。

3. **simpleperf**（`system/extras/simpleperf/`）利用内核的 `perf_events` 子系统进行 CPU 性能分析，支持硬件计数器、通过 DWARF 展开（DWARF unwinding）生成调用图，以及具有 JIT 感知（JIT-aware）的符号解析。

4. **heapprofd**（`external/perfetto/src/profiling/memory/`）通过对 malloc/free 调用进行泊松采样（Poisson sampling），并使用共享内存传输到 Perfetto，实现低开销的原生堆性能分析。

5. **dumpsys**（`frameworks/native/cmds/dumpsys/`）提供对每个已注册 Binder 服务诊断状态的统一访问，支持优先级过滤、超时保护和 Proto 输出。

6. **Winscope**（`development/tools/winscope/`）捕获 WindowManager 和 SurfaceFlinger 状态的时间序列快照，用于调试窗口层次结构和过渡问题。

7. **bugreport/dumpstate**（`frameworks/native/cmds/dumpstate/`）将以上所有内容聚合到一个 ZIP 文件中，用于离线分析，采用并行转储收集和进度跟踪。

8. **debuggerd/tombstoned**（`system/core/debuggerd/`）提供自动的崩溃转储生成，通过 ptrace 捕获寄存器、栈展开、通过 VM 进程 fork 的内存快照，并与 GWP-ASan 和 Scudo 集成以诊断内存错误。墓碑文件（Tombstones）现在还会记录崩溃进程的父 PID（`ppid`，参见 `system/core/debuggerd/proto/tombstone.proto`）。

9. **Profiling Mainline 模块**（`packages/modules/Profiling/`）将 Perfetto、heapprofd 和 simpleperf 封装在安全、限速的应用 API 后面，并提供经过脱敏的结果。Android 17 将其触发器目录扩展为十二种类型，增加了结果传递确认和旧文件清理功能，并引入了 **异常检测器**（`anomaly-detector/`）：一个规则驱动的子系统，监视诸如 binder 垃圾消息（binder spam）等信号，并通过 `TRIGGER_TYPE_ANOMALY` 路径自动捕获脱敏的跟踪结果。**UprobeStats**（`packages/modules/UprobeStats/`）与它并列，提供由服务器配置的系统进程 uprobe + eBPF 插桩，在 17 中增加了 binder 事务探针和 `dynamic_instrumentation` 事件 API。

这些工具设计为协同工作：使用 logcat 和 bugreport 进行初步诊断，Perfetto 进行时间分析，simpleperf 进行 CPU 性能分析，heapprofd 进行内存性能分析，dumpsys 进行服务状态检查，tombstones 进行崩溃调查，以及 Profiling 模块（及其异常检测器）进行安全、自动、生产级的捕获。掌握这套工具集对于任何 Android 平台工程师来说都是必不可少的。