# 第 9 章：Binder IPC

Binder 是 Android 跨进程通信（IPC）的核心。每一次 Activity 启动、每一次服务调用、每一次权限检查、每一次 Surface 合成，都要经过 Binder。它不仅仅是一种 IPC 机制——它是使 Android 组件架构成为可能的面向对象中间件。理解 Binder 是理解 AOSP 中其他一切的前提。

本章将对 Binder 进行剖析，从内核驱动，到 C++ 和 Rust 用户空间库，到 AIDL 代码生成工具链，再向上到充当系统名称服务的 `servicemanager`。到最后，你将能够追踪一笔完整的事务，从客户端进程穿过内核进入服务端进程，并且你将构建出自己的 Binder 服务。

---
## 9.1 为什么使用 Binder？

### 9.1.1 问题：为移动操作系统提供安全、快速的进程间通信（IPC）

Android 在独立进程中运行着几十种系统服务（Activity 管理器、窗口管理器、包管理器、SurfaceFlinger 等）。运行在各自沙盒进程中的应用需要每秒数百次地与这些服务通信。进程间通信（IPC）机制必须满足以下若干硬性要求：

1. **基于身份的认证机制**：内核必须能够权威地识别调用者（UID、PID、SELinux 上下文），以便服务端做出访问控制决策。传统的 Unix IPC（管道、Unix 套接字）可以通过 `SO_PEERCRED` 传递凭据，但这是以连接为单位，而非以事务为单位。

2. **对象引用的语义能力**：客户端应当能够持有指向服务端进程中某个特定对象的引用。当该对象消亡时，客户端应收到死亡通知。当最后一个引用被释放后，该对象应被清理。

3. **单拷贝数据传输**：为提升移动硬件上的性能，数据在地址空间之间至多应被拷贝一次。传统的消息传递（管道、消息队列）需要先从发送方到内核拷贝一次，再从内核到接收方拷贝一次——总共两次拷贝。

4. **同步及异步调用支持**：必须同时支持请求-应答（同步）和发后即忘（oneway/异步）这两种模式。

5. **线程池管理**：内核应当能够管理服务端进程中的一个线程池，根据需要创建新线程并回收空闲线程。

### 9.1.2 历史背景

Binder 的起源早于 Android。它源于由 Be 公司（BeOS 的创作者）在 21 世纪初开发的 OpenBinder，主要开发者包括 Dianne Hackborn 等人。当 Palm 公司收购了 Be 的技术后，OpenBinder 得以继续发展。Google 构建 Android 时，其团队（包括 Hackborn）将 OpenBinder 改编成了后来的 Android Binder。

原始设计的关键洞察在于，移动设备需要一个基于「能力」的 IPC 系统，其中对象引用即充当能力（Capability）。Unix IPC 机制是面向信道的（你连接到一个具名端点），而非面向对象的（你持有指向特定对象的引用）。Binder 通过内核驱动提供对象引用语义，弥补了这之间的差距。

该内核驱动最初位于内核主线之外（位于 Android 内核的 `drivers/staging/android/` 目录下）。多年间，它经过清理后被合并到了上游 Linux 内核的 `drivers/android/` 下。现代 Linux 内核（5.0+）已包含 Binder 驱动，无需任何 Android 专属补丁。

### 9.1.3 与传统 Unix IPC 的对比

| 机制 | 拷贝次数 | 身份识别 | 对象引用 | 线程管理 |
|------|--------|--------|--------|--------|
| **管道** | 2（写 + 读） | 无（每条消息） | 否 | 否 |
| **Unix 套接字** | 2（发送 + 接收） | SO_PEERCRED（每个连接） | 否 | 否 |
| **共享内存** | 0 | 无 | 否 | 否 |
| **SysV 消息队列** | 2 | 有限（UID 检查） | 否 | 否 |
| **Binder** | **1**（驱动拷贝到接收端 mmap 的缓冲区） | **每事务**（UID、PID、SELinux SID） | **是**（引用计数、死亡通知） | **是**（内核管理的线程池） |

**管道和 Unix 套接字**需要两次拷贝：第一次从发送方缓冲区到内核，第二次从内核到接收方缓冲区。它们不提供每条消息的身份识别——`SO_PEERCRED` 只告诉你谁打开了连接，而不是在复用的连接上谁发送了特定消息。

**共享内存**（`ashmem` 或 `memfd`）实现了零拷贝，但不提供同步、消息成帧和身份识别。它通常与 Binder **结合**使用（例如，SurfaceFlinger 使用共享内存缓冲区做数据交换，但使用 Binder 做控制通道）。

**Binder** 通过内存映射实现单次拷贝：内核映射接收方地址空间中的一块区域，然后将发送方的数据直接拷贝到该区域。接收方从其自身映射的内存中读取数据，无需额外拷贝。

### 9.1.4 单拷贝机制

当一个进程打开 `/dev/binder` 后，它会调用 `mmap()` 来映射 Binder 缓冲区。这在 `ProcessState.cpp` 中有定义：

```cpp
// frameworks/native/libs/binder/ProcessState.cpp
#define BINDER_VM_SIZE ((1 * 1024 * 1024) - sysconf(_SC_PAGE_SIZE) * 2)
```

这将创建一个约 1 MB 的缓冲区（减去两个用作保护页的页面）。当有事务到达时，Binder 驱动会在接收方的映射区域内分配空间，并将发送方数据直接拷贝到此处。接收方从其自己的虚拟地址空间中读取数据——这就是单拷贝。

```
Sender                    Kernel                    Receiver
┌─────────┐    copy_from_user     ┌──────────────┐
│  Parcel │ ─────────────────────>│  Receiver's  │
│  data   │                       │  mmap buffer │
└─────────┘                       └──────────────┘
                                        │
                                        │ (already in receiver's
                                        │  address space)
                                        v
                                  ┌──────────────┐
                                  │  Receiver    │
                                  │  reads data  │
                                  └──────────────┘
```

### 9.1.5 基于身份的访问控制

每次 Binder 事务都携带发送方的 UID 和 PID，这些信息由内核驱动注入（而非由用户空间提供），发送方无法伪造这些值。接收方进程通过以下方式读取：

```cpp
// frameworks/native/libs/binder/include/binder/IPCThreadState.h
[[nodiscard]] pid_t getCallingPid() const;
[[nodiscard]] uid_t getCallingUid() const;
[[nodiscard]] const char* getCallingSid() const;  // SELinux Security ID
```

这种每事务的身份信息是 Android 权限模型的基础。当应用调用 `ActivityManager.startActivity()` 时，`system_server` 收到 Binder 事务，读取调用方的 UID，并检查该 UID 是否具备所需权限。

### 9.1.6 对象引用与死亡通知

Binder 提供了分布式对象模型。服务端创建一个 `BBinder` 对象（即 "节点"）。当它将该对象通过 Binder 发送给客户端时，客户端收到的是一个 `BpBinder`（即 "代理"）。内核驱动会维护节点上的引用计数——当所有代理都被释放后，该节点即可被垃圾回收。

如果服务端进程终止，内核驱动会向每个注册了 `DeathRecipient` 的客户端发送一条 `BR_DEAD_BINDER` 通知：

```cpp
// frameworks/native/libs/binder/include/binder/IBinder.h
class DeathRecipient : public virtual RefBase {
public:
    virtual void binderDied(const wp<IBinder>& who) = 0;
};

virtual status_t linkToDeath(const sp<DeathRecipient>& recipient,
                             void* cookie = nullptr,
                             uint32_t flags = 0) = 0;
```

这就是 Android 检测应用崩溃并在 `ActivityManagerService`、`WindowManagerService` 等服务中触发清理工作的机制。

### 9.1.7 三类 Binder 域

现代 Android 包含三个独立的 Binder 设备节点，每个都有各自的上下文管理器。Project Treble（Android 8.0）引入了此划分，以在 IPC 层强制隔离框架（Framework）与供应商（Vendor）的边界：

```mermaid
graph TB
    subgraph "Framework Domain"
        A[Apps] <-->|"/dev/binder"| B[system_server]
        B <-->|"/dev/binder"| C[servicemanager]
    end

    subgraph "HAL Domain (deprecated)"
        D["Framework<br/>clients"] <-->|"/dev/hwbinder"| E[HAL services]
        E <-->|"/dev/hwbinder"| F[hwservicemanager]
    end

    subgraph "Vendor Domain"
        G["Vendor<br/>processes"] <-->|"/dev/vndbinder"| H[Vendor services]
        H <-->|"/dev/vndbinder"| I[vndservicemanager]
    end

    style A fill:#e1f5fe
    style B fill:#e1f5fe
    style C fill:#e1f5fe
    style D fill:#fff3e0
    style E fill:#fff3e0
    style F fill:#fff3e0
    style G fill:#e8f5e9
    style H fill:#e8f5e9
    style I fill:#e8f5e9
```

| 域 | 设备 | 上下文管理器 | 接口语言 | 状态 |
|---|---|---|---|---|
| 框架 | `/dev/binder` | `servicemanager` | AIDL | 活跃 |
| HAL | `/dev/hwbinder` | `hwservicemanager` | HIDL | **已弃用**（Android 13+） |
| 供应商 | `/dev/vndbinder` | `vndservicemanager` | AIDL | 活跃 |

SELinux 策略会强制执行这些边界：供应商进程不能打开 `/dev/binder`，而框架进程不应打开 `/dev/vndbinder`。进程的默认设备取决于构建变体：

```cpp
// frameworks/native/libs/binder/ProcessState.cpp
#ifdef __ANDROID_VNDK__
const char* kDefaultDriver = "/dev/vndbinder";
#else
const char* kDefaultDriver = "/dev/binder";
#endif
```

§9.6 将深入介绍 HAL 域（`hwservicemanager` 以及 HIDL 向 AIDL 的迁移）。
## 9.2 Binder 驱动（Binder Driver）

Binder 驱动是一个 Linux 内核模块（现已主线化，位于上游内核的
`drivers/android/` 下）。它实现了一个字符设备（`/dev/binder`），
用户空间通过 `ioctl()` 和 `mmap()` 与之通信。

### 9.2.1 关键 ioctl 命令

驱动暴露出多个 ioctl 命令。最重要的包括：

| ioctl | 用途 |
|-------|---------|
| `BINDER_WRITE_READ` | 主力命令：在一次调用中发送命令并接收响应 |
| `BINDER_SET_MAX_THREADS` | 配置内核管理的最大线程数 |
| `BINDER_SET_CONTEXT_MGR` | 将调用进程声明为上下文管理器（context manager），即 Service Manager |
| `BINDER_SET_CONTEXT_MGR_EXT` | 同上，但带有安全上下文标志 |
| `BINDER_GET_NODE_DEBUG_INFO` | 获取 Binder 节点的调试信息 |
| `BINDER_GET_NODE_INFO_FOR_REF` | 获取某个句柄（handle）的引用计数信息 |

`binder_module.h` 头文件充当用户空间和内核接口之间的桥梁：

```c
// frameworks/native/libs/binder/ndk/include_cpp/android/binder_module.h
struct binder_module {
    unsigned long token;
    unsigned long cookie;
};
```

### 9.2.2 BINDER_WRITE_READ 结构体

所有事务数据都通过 `binder_write_read` 结构体流转：

```c
struct binder_write_read {
    binder_size_t write_size;    // 写入缓冲区大小
    binder_size_t write_consumed;// 已消费的写入字节数
    binder_uintptr_t write_buffer;// 写入缓冲区用户空间地址
    binder_size_t read_size;     // 读取缓冲区大小
    binder_size_t read_consumed; // 已消费的读取字节数
    binder_uintptr_t read_buffer; // 读取缓冲区用户空间地址
};
```

单次 `ioctl(fd, BINDER_WRITE_READ, &bwr)` 调用既可以发送外出命令，
也可以接收传入的响应。这正是 `IPCThreadState::talkWithDriver()` 的工作方式：

```cpp
status_t IPCThreadState::talkWithDriver(bool doReceive)
{
    binder_write_read bwr;
    // ... 填充 bwr.write_buffer 和 bwr.read_buffer ...
    ioctl(mProcess->mDriverFD, BINDER_WRITE_READ, &bwr);
    // ... 处理 bwr.read_buffer 中的响应 ...
}
```

### 9.2.3 事务协议：BC_ 和 BR_ 命令

写入缓冲区包含 **BC_ (Binder Command)** 命令码。
读取缓冲区返回 **BR_ (Binder Return)** 返回码。
完整的命令集定义在内核头文件中，并回显于 `IPCThreadState.cpp`：

**BC_（命令——用户空间到驱动）：**

```cpp
// frameworks/native/libs/binder/IPCThreadState.cpp
enum {
    BC_TRANSACTION = _IOW('c', 0, struct binder_transaction_data),
    BC_REPLY       = _IOW('c', 1, struct binder_transaction_data),
    BC_ACQUIRE     = _IOW('c', 2, int),
    BC_RELEASE     = _IOW('c', 3, int),
    BC_INCREFS     = _IOW('c', 4, int),
    BC_DECREFS     = _IOW('c', 5, int),
    BC_FREE_BUFFER = _IOW('c', 6, void *),
    BC_REGISTER_LOOPER  = _IO('c', 7),
    BC_ENTER_LOOPER     = _IO('c', 8),
    BC_EXIT_LOOPER      = _IO('c', 9),
    // ...
};
```

**BR_（返回——驱动到用户空间）：**

```cpp
enum {
    BR_TRANSACTION  = _IOR('r', 2, struct binder_transaction_data),
    BR_REPLY        = _IOR('r', 3, struct binder_transaction_data),
    BR_DEAD_BINDER  = _IOR('r', 5, void *),
    BR_FAILED_REPLY = _IO('r', 6),
    BR_SPAWN_LOOPER = _IO('r', 10),
    // ...
};
```

### 9.2.4 事务数据结构

每个 `BC_TRANSACTION` 和 `BR_TRANSACTION` 都携带一个 `binder_transaction_data`：

```c
struct binder_transaction_data {
    union {
        __u32 handle;
        binder_uintptr_t ptr;   // 目标 BBinder 指针
    } target;
    binder_uintptr_t cookie;    // BBinder 的内核标识
    __u32 code;                 // 事务码（如：START_RINGTONE）
    __u32 flags;
    __s32 sender_pid;           // 由内核填写
    uid_t sender_euid;          // 由内核填写
    binder_size_t data_size;
    binder_size_t offsets_size;
    union {
        struct {
            binder_uintptr_t buffer;
            binder_uintptr_t offsets;
        } ptr;
        __u8 buf[8];
    } data;
};
```

`sender_pid` 和 `sender_euid` 字段由内核驱动填写，而非用户空间。
这正是 Binder 身份不可伪造的原因。

### 9.2.5 完整事务流程

下图展示了一个同步（synchronous）Binder 事务的完整生命周期：

```mermaid
sequenceDiagram
    participant CA as 客户端应用
    participant CD as /dev/binder (驱动)
    participant SA as 服务端应用
    CA->>CD: ioctl(BC_TRANSACTION)
    CD->>SA: mmap 缓冲区 (BR_TRANSACTION)
    SA->>SA: 处理命令
    SA->>CD: ioctl(BC_REPLY)
    CD->>CA: mmap 缓冲区 (BR_REPLY)
    CA->>CA: 读取回复
```

对于**单向（oneway / 异步）**事务，流程更短：

```mermaid
sequenceDiagram
    participant CA as 客户端应用
    participant CD as /dev/binder (驱动)
    participant SA as 服务端应用
    CA->>CD: ioctl(BC_TRANSACTION, TF_ONE_WAY)
    CD->>SA: mmap 缓冲区 (BR_TRANSACTION)
    Note over CA: ioctl 立即返回
    SA->>SA: 处理命令（无回复）
```

### 9.2.6 内存映射与缓冲区管理

当 `ProcessState` 打开 Binder 驱动时，它会调用 `mmap()`：

```cpp
// frameworks/native/libs/binder/ProcessState.cpp
mDriverFD = open("/dev/binder", O_RDWR);
mVMStart = mmap(0, BINDER_VM_SIZE, PROT_READ,
                MAP_PRIVATE | MAP_NORESERVE, mDriverFD, 0);
```

这个 1 MB（减去保护页）的缓冲区在用户空间中被映射为只读——只有内核可以向其中写入。
驱动在这个缓冲区中为传入的事务分配子区域。接收方处理完事务后，必须发出
`BC_FREE_BUFFER` 将缓冲区归还给驱动。

这个缓冲区大小是所有并发传入事务总大小的硬限制。如果某个进程有过多待处理的事务，
缓冲区会填满，新的事务将失败并返回 `FAILED_TRANSACTION`。
这就是当 Binder 缓冲区使用率高时系统会记录警告的原因。

### 9.2.7 引用计数

驱动维护 Binder 节点的引用计数。有四个命令用于管理引用：

| 命令 | 效果 |
|---------|--------|
| `BC_INCREFS` | 增加弱引用（weak reference）计数 |
| `BC_ACQUIRE` | 增加强引用（strong reference）计数 |
| `BC_RELEASE` | 减少强引用计数 |
| `BC_DECREFS` | 减少弱引用计数 |

在 `IPCThreadState.cpp` 中：

```cpp
void IPCThreadState::decStrongHandle(int32_t handle)
{
    mOut.writeInt32(BC_RELEASE);
    mOut.writeInt32(handle);
}
```

当强引用计数降为零且没有弱引用时，内核驱动会清理该节点。

### 9.2.8 死亡通知

当某个进程死亡时，内核驱动会遍历该进程中持有的所有 Binder 节点引用，
并向每个注册了死亡通知（death notification）的进程发送 `BR_DEAD_BINDER`：

```cpp
status_t BpBinder::linkToDeath(
    const sp<DeathRecipient>& recipient, void* cookie, uint32_t flags)
{
    // ... 向驱动发送 BC_REQUEST_DEATH_NOTIFICATION ...
}
```

### 9.2.9 冻结进程通知

Android 14 及以上版本增加了进程冻结（process freezing）支持。
当进程被冻结时（例如，freezer cgroup 中的缓存应用），驱动可以通知客户端：

```cpp
// frameworks/native/libs/binder/include/binder/Binder.h
class FrozenStateChangeCallback : public virtual RefBase {
public:
    virtual void onFrozenStateChanged(bool frozen) = 0;
};
```

`FrozenStateChangeCallback` 接口允许客户端做出响应：

```cpp
// 客户端实现
class MyCallback : public FrozenStateChangeCallback {
    void onFrozenStateChanged(bool frozen) override {
        // 冻结/解冻处理逻辑
    }
};
```

### 9.2.10 线程池管理

驱动在每个进程中管理一个线程池。当所有现有线程都忙于处理事务且有新事务到达时，
驱动会发送 `BR_SPAWN_LOOPER` 通知进程创建一个新线程。
最大线程数通过以下方式配置：

```cpp
ioctl(fd, BINDER_SET_MAX_THREADS, 15);
```

默认最大线程数为 15：

```cpp
// frameworks/native/libs/binder/ProcessState.cpp
#define DEFAULT_MAX_BINDER_THREADS 15
```

### 9.2.11 成为上下文管理器

每个 Binder 域中只能有一个进程成为“上下文管理器（context manager）”——
即持有句柄 0 的进程。这就是 `servicemanager` 注册自身的方式：

```cpp
// frameworks/native/cmds/servicemanager/main.cpp
int main() {
    // ...
    ioctl(bs, BINDER_SET_CONTEXT_MGR_EXT, &flags);
    // ...
}
```

`FLAT_BINDER_FLAG_TXN_SECURITY_CTX` 标志请求驱动在每个发往上下文管理器的事务中包含 SELinux 安全上下文。

---
## 9.3 libbinder（C++ 和 Rust）

源代码目录：`frameworks/native/libs/binder/`

该目录包含大约 80 个源文件，实现了用户空间的 Binder 框架。关键类形成了清晰的层次结构：

```mermaid
classDiagram
    class RefBase {
        <<abstract>>
    }
    class IBinder {
        <<abstract>>
        +transact(code, data, reply, flags)*
        +linkToDeath(recipient)*
        +queryLocalInterface(descriptor)*
        +localBinder()* BBinder*
        +remoteBinder()* BpBinder*
    }
    class BBinder {
        +transact(code, data, reply, flags)
        #onTransact(code, data, reply, flags)*
        +setRequestingSid(bool)
        +setExtension(IBinder)
    }
    class BpBinder {
        +transact(code, data, reply, flags)
        +sendObituary()
        -mHandle : Handle
        -mObituaries : Vector~Obituary~
    }
    class IInterface {
        <<abstract>>
        +asBinder()*
    }
    class BnInterface~T~ {
        +queryLocalInterface()
    }
    class BpInterface~T~ {
    }
    class BpRefBase {
        #remote() IBinder*
    }

    RefBase <|-- IBinder
    IBinder <|-- BBinder
    IBinder <|-- BpBinder
    RefBase <|-- IInterface
    IInterface <|-- BnInterface
    BBinder <|-- BnInterface
    IInterface <|-- BpInterface
    BpRefBase <|-- BpInterface
    RefBase <|-- BpRefBase
```

### 9.3.1 IBinder——基础接口

`IBinder` 是所有 Binder 对象的抽象基类。其最重要的成员是 `transact()`：

```cpp
// frameworks/native/libs/binder/include/binder/IBinder.h (line ~186)
virtual status_t transact(uint32_t code,
                          const Parcel& data,
                          Parcel* reply,
                          uint32_t flags = 0) = 0;
```

它还定义了众所周知的事务码：

```cpp
// frameworks/native/libs/binder/include/binder/IBinder.h (line ~54)
enum {
    FIRST_CALL_TRANSACTION = 0x00000001,
    LAST_CALL_TRANSACTION = 0x00ffffff,

    PING_TRANSACTION        = B_PACK_CHARS('_', 'P', 'N', 'G'),
    DUMP_TRANSACTION        = B_PACK_CHARS('_', 'D', 'M', 'P'),
    SHELL_COMMAND_TRANSACTION = B_PACK_CHARS('_', 'C', 'M', 'D'),
    INTERFACE_TRANSACTION   = B_PACK_CHARS('_', 'N', 'T', 'F'),
    EXTENSION_TRANSACTION   = B_PACK_CHARS('_', 'E', 'X', 'T'),
    DEBUG_PID_TRANSACTION   = B_PACK_CHARS('_', 'P', 'I', 'D'),
    SET_RPC_CLIENT_TRANSACTION = B_PACK_CHARS('_', 'R', 'P', 'C'),

    FLAG_ONEWAY     = 0x00000001,
    FLAG_CLEAR_BUF  = 0x00000020,
    FLAG_PRIVATE_VENDOR = 0x10000000,
};
```

`B_PACK_CHARS` 宏将四个 ASCII 字符编码为一个 32 位整数，从而创建出可读的十六进制事务码（如 `_PNG`、`_DMP` 等）。这些是所有 Binder 对象都能理解的“元事务（meta-transactions）”。

接口特定的事务使用从 `FIRST_CALL_TRANSACTION`（1）开始的代码。AIDL 从这个基数开始顺序为方法编号。

### 9.3.2 BBinder——服务端对象

`BBinder` 表示一个本地 Binder 对象——即存在于当前进程中的对象。它是服务端。

```cpp
// frameworks/native/libs/binder/include/binder/Binder.h (line ~31)
class BBinder : public IBinder {
public:
    BBinder();
    virtual const String16& getInterfaceDescriptor() const;
    virtual bool isBinderAlive() const;
    virtual status_t pingBinder();

    // transact() is final -- it calls onTransact()
    virtual status_t transact(uint32_t code, const Parcel& data,
                              Parcel* reply, uint32_t flags = 0) final;

protected:
    virtual ~BBinder();
    // Subclasses override this to handle transactions
    virtual status_t onTransact(uint32_t code, const Parcel& data,
                                Parcel* reply, uint32_t flags = 0);
};
```

`transact()` 方法被标记为 `final`——派生类改为重写 `onTransact()`。这是一种模板方法模式（Template Method pattern）：`transact()` 处理元事务（ping、dump、shell 命令等），并将接口特定的调用委托给 `onTransact()`。

这些类的大小经过精心控制，并通过 `static_assert` 强制执行：

```cpp
// frameworks/native/libs/binder/Binder.cpp (line ~54)
#ifdef __LP64__
static_assert(sizeof(IBinder) == 24);
static_assert(sizeof(BBinder) == 40);
#else
static_assert(sizeof(IBinder) == 12);
static_assert(sizeof(BBinder) == 20);
#endif
```

这些大小是冻结的，因为 `BBinder` 是预构建供应商库所使用的 ABI（应用程序二进制接口）的一部分。

### 9.3.3 BpBinder——客户端代理

`BpBinder` 是另一进程中 Binder 对象的代理。它持有一个内核句柄（一个整数）或一个 RPC 会话引用：

```cpp
// frameworks/native/libs/binder/include/binder/BpBinder.h (line ~180)
struct BinderHandle {
    int32_t handle;
};
struct RpcHandle {
    sp<RpcSession> session;
    uint64_t address;
};
using Handle = std::variant<BinderHandle, RpcHandle>;
```

当你在 `BpBinder` 上调用 `transact()` 时，它会委托给 `IPCThreadState::transact()`，后者打包数据并将其发送到内核：

```cpp
// frameworks/native/libs/binder/IPCThreadState.cpp (line ~919)
status_t IPCThreadState::transact(int32_t handle,
                                  uint32_t code, const Parcel& data,
                                  Parcel* reply, uint32_t flags)
{
    // ...
    flags |= TF_ACCEPT_FDS;
    err = writeTransactionData(BC_TRANSACTION, flags, handle, code, data, nullptr);

    if (err != NO_ERROR) {
        if (reply) reply->setError(err);
        return (mLastError = err);
    }

    if ((flags & TF_ONE_WAY) == 0) {
        // Synchronous: wait for reply
        if (reply) {
            err = waitForResponse(reply);
        } else {
            Parcel fakeReply;
            err = waitForResponse(&fakeReply);
        }
    } else {
        // Oneway: just wait for TRANSACTION_COMPLETE
        err = waitForResponse(nullptr, nullptr);
    }
    return err;
}
```

#### Binder 代理节流

BpBinder 包含复杂的代理计数跟踪，以防止 Binder 代理泄漏（这是系统不稳定的常见原因）：

```cpp
// frameworks/native/libs/binder/BpBinder.cpp (line ~71)
uint32_t BpBinder::sBinderProxyCountHighWatermark = 2500;
uint32_t BpBinder::sBinderProxyCountLowWatermark = 2000;
uint32_t BpBinder::sBinderProxyCountWarningWatermark = 2250;
```

当一个进程积累了超过 2500 个 Binder 代理引用（通常是由于泄漏）时，系统会触发一个回调，该回调可以终止违规进程。

### 9.3.4 ProcessState——每进程单例

`ProcessState` 是一个单例，管理整个进程的 Binder 驱动程序连接：

```cpp
// frameworks/native/libs/binder/ProcessState.cpp (line ~106)
sp<ProcessState> ProcessState::self()
{
    return init(kDefaultDriver, false /*requireDefault*/);
}
```

它打开 Binder 驱动程序、mmap 缓冲区，并管理句柄到对象的映射。关键职责：

1. **驱动程序初始化：** 打开 `/dev/binder`（或 `/dev/vndbinder`），mmap 事务缓冲区。
2. **句柄表：** 将内核句柄映射到 `BpBinder` 对象：
   ```cpp
   struct handle_entry {
       IBinder* binder;
       RefBase::weakref_type* refs;
   };
   Vector<handle_entry> mHandleToObject;
   ```
3. **上下文对象：** 句柄 0 是上下文管理器（`servicemanager`）：
   ```cpp
   sp<IBinder> ProcessState::getContextObject(const sp<IBinder>& /*caller*/)
   {
       sp<IBinder> context = getStrongProxyForHandle(0);
       // ...
       return context;
   }
   ```
4. **线程池：** 产生并管理 Binder 线程：
   ```cpp
   void ProcessState::startThreadPool()
   {
       std::unique_lock<std::mutex> _l(mLock);
       if (!mThreadPoolStarted) {
           mThreadPoolStarted = true;
           spawnPooledThread(true);
       }
   }
   ```
5. **Fork 安全性：** Binder 不能在 `fork()` 之后使用，因为内核驱动程序状态是每个进程独立的。`ProcessState` 安装了 `pthread_atfork` 处理程序：
   ```cpp
   int ret = pthread_atfork(ProcessState::onFork,
                            ProcessState::parentPostFork,
                            ProcessState::childPostFork);
   ```

### 9.3.5 IPCThreadState——每线程状态

`IPCThreadState` 是一个线程本地对象，管理与 Binder 驱动程序的实际通信：

```cpp
// frameworks/native/libs/binder/IPCThreadState.cpp (line ~374)
IPCThreadState* IPCThreadState::self()
{
    if (gHaveTLS.load(std::memory_order_acquire)) {
restart:
        const pthread_key_t k = gTLS;
        IPCThreadState* st = (IPCThreadState*)pthread_getspecific(k);
        if (st) return st;
        return new IPCThreadState;
    }
    // ...first-time TLS setup...
}
```

关键成员：

```cpp
// frameworks/native/libs/binder/include/binder/IPCThreadState.h (line ~240)
const sp<ProcessState>    mProcess;
Vector<BBinder*>          mPendingStrongDerefs;
Vector<RefBase::weakref_type*> mPendingWeakDerefs;
Parcel                    mIn;     // incoming data from driver
Parcel                    mOut;    // outgoing data to driver
pid_t                     mCallingPid;
const char*               mCallingSid;
uid_t                     mCallingUid;
int32_t                   mWorkSource;
```

`mIn` 和 `mOut` 的 `Parcel` 对象充当 `BINDER_WRITE_READ` ioctl 的写入和读取缓冲区。它们初始化容量为 256 字节：

```cpp
// frameworks/native/libs/binder/IPCThreadState.cpp (line ~1127)
IPCThreadState::IPCThreadState()
      : mProcess(ProcessState::self()),
        // ...
{
    pthread_setspecific(gTLS, this);
    clearCaller();
    mIn.setDataCapacity(256);
    mOut.setDataCapacity(256);
}
```

### 9.3.6 线程池循环

当一个线程加入 Binder 线程池时，它会进入一个处理事务的循环：

```cpp
// frameworks/native/libs/binder/IPCThreadState.cpp (line ~839)
void IPCThreadState::joinThreadPool(bool isMain)
{
    mProcess->mCurrentThreads++;
    mOut.writeInt32(isMain ? BC_ENTER_LOOPER : BC_REGISTER_LOOPER);

    mIsLooper = true;
    status_t result;
    do {
        processPendingDerefs();
        // now get the next command to be processed, waiting if necessary
        result = getAndExecuteCommand();

        // Let this thread exit the thread pool if it is no longer
        // needed and it is not the main process thread.
        if(result == TIMED_OUT && !isMain) {
            break;
        }
    } while (result != -ECONNREFUSED && result != -EBADF);

    mOut.writeInt32(BC_EXIT_LOOPER);
    mIsLooper = false;
    // ...
}
```

`BC_ENTER_LOOPER`（主线程）和 `BC_REGISTER_LOOPER`（衍生线程）之间的区别告诉驱动程序：主线程永远不应超时，而衍生线程可以被回收。

### 9.3.7 事务执行

当事务到达时，`getAndExecuteCommand()` 读取并分发它：

```cpp
// frameworks/native/libs/binder/IPCThreadState.cpp (line ~730)
status_t IPCThreadState::getAndExecuteCommand()
{
    status_t result;
    int32_t cmd;

    result = talkWithDriver();
    if (result >= NO_ERROR) {
        size_t IN = mIn.dataAvail();
        if (IN < sizeof(int32_t)) return result;
        cmd = mIn.readInt32();

        size_t newThreadsCount =
            mProcess->mExecutingThreadsCount.fetch_add(1) + 1;
        // ...starvation detection...

        result = executeCommand(cmd);

        // ...thread count bookkeeping...
    }
    return result;
}
```

饥饿检测值得注意：如果所有线程都繁忙超过 100 毫秒，系统会记录一个错误：

```cpp
if (starvationTime > 100ms) {
    ALOGE("binder thread pool (%zu threads) starved for %" PRId64 " ms",
          maxThreads, to_ms(starvationTime));
}
```

### 9.3.8 调用者身份管理

Binder 的一个关键功能是能够临时清除调用者身份，以便代表调用者执行特权操作：

```cpp
// frameworks/native/libs/binder/IPCThreadState.cpp (line ~562)
int64_t IPCThreadState::clearCallingIdentity()
{
    int64_t token = packCallingIdentity(mHasExplicitIdentity,
                                        mCallingUid, mCallingPid);
    clearCaller();
    mHasExplicitIdentity = true;
    return token;
}
```

身份被打包成一个 64 位的令牌：

```
 32b          1b              1b                 30b
[ calling uid | calling pid(sign) | has explicit identity | calling pid(rest) ]
```

这就是在 system_server 中无处不在的 `Binder.clearCallingIdentity()` / `Binder.restoreCallingIdentity()` 模式。

### 9.3.9 IInterface 和模板模式

`IInterface` 是类型化 Binder 接口的基类。模板类 `BnInterface<T>` 和 `BpInterface<T>` 创建服务端和客户端：

```cpp
// frameworks/native/libs/binder/include/binder/IInterface.h (line ~69)
template <typename INTERFACE>
class BnInterface : public INTERFACE, public BBinder {
public:
    virtual sp<IInterface> queryLocalInterface(const String16& _descriptor);
    virtual const String16& getInterfaceDescriptor() const;
    typedef INTERFACE BaseInterface;
protected:
    virtual IBinder* onAsBinder();
};

template <typename INTERFACE>
class BpInterface : public INTERFACE, public BpRefBase {
public:
    explicit BpInterface(const sp<IBinder>& remote);
    typedef INTERFACE BaseInterface;
protected:
    virtual IBinder* onAsBinder();
};
```

`interface_cast<>` 模板将一个 `IBinder` 转换为类型化接口：

```cpp
template<typename INTERFACE>
inline sp<INTERFACE> interface_cast(const sp<IBinder>& obj)
{
    return INTERFACE::asInterface(obj);
}
```

### 9.3.10 Parcel 类

`Parcel` 是 Binder 事务的序列化容器。它持有类型化数据、Binder 对象引用和文件描述符：

```cpp
// frameworks/native/libs/binder/include/binder/Parcel.h (line ~64)
class Parcel {
    friend class IPCThreadState;
    friend class RpcState;
public:
    Parcel();
    ~Parcel();

    const uint8_t* data() const;
    size_t dataSize() const;
    size_t dataAvail() const;
    size_t dataPosition() const;
    // ...
};
```

Parcel 支持写入基本类型（`writeInt32`、`writeFloat`、`writeString16`）、Binder 引用（`writeStrongBinder`）、文件描述符（`writeFileDescriptor`）和复杂类型（`writeParcelable`）。

### 9.3.11 Rust Binder

源代码目录：`frameworks/native/libs/binder/rust/`

Android 支持通过 NDK Binder 库的安全包装器，使用 Rust 编写 Binder 服务。关键类型与 C++ 层次结构相对应：

```rust
// frameworks/native/libs/binder/rust/src/proxy.rs
/// A strong reference to a Binder remote object.
/// This struct encapsulates the generic C++ `sp<IBinder>` class.
pub struct SpIBinder(ptr::NonNull<sys::AIBinder>);
```

```rust
// frameworks/native/libs/binder/rust/src/native.rs
/// Rust wrapper around Binder remotable objects.
/// Implements the C++ `BBinder` class.
#[repr(C)]
pub struct Binder<T: Remotable> {
    ibinder: *mut sys::AIBinder,
    rust_object: *mut T,
}
```

`Interface` 特质（trait）是 Rust 中 `IInterface` 的等价物：

```rust
// frameworks/native/libs/binder/rust/src/binder.rs
/// Super-trait for Binder interfaces.
/// This is equivalent `IInterface` in C++.
pub trait Interface: Send + Sync + DowncastSync {
    fn as_binder(&self) -> SpIBinder {
        panic!("This object was not a Binder object and cannot be converted into an SpIBinder.")
    }

    fn dump(&self, _writer: &mut dyn Write, _args: &[&CStr]) -> Result<()> {
        Ok(())
    }
}
```

AIDL 编译器生成的 Rust 代码使用了 `declare_binder_interface!` 宏：

```rust
// frameworks/native/libs/binder/rust/src/lib.rs (example from docs)
declare_binder_interface! {
    ITest["android.os.ITest"] {
        native: BnTest(on_transact),
        proxy: BpTest,
    }
}
```

Rust Binder 库构建在 NDK Binder API（`libbinder_ndk`）之上，这使得它可以在无法依赖平台 `libbinder.so` 的 APEX 模块中使用。

### 9.3.12 完整的类层次结构

```mermaid
graph TD
    subgraph "Server Side (BBinder)"
        A[IBinder] --> B[BBinder]
        B --> C["BnInterface&lt;IFoo&gt;"]
        C --> D["BnFoo (generated)"]
        D --> E["FooImpl (user code)"]
    end

    subgraph "Client Side (BpBinder)"
        A --> F[BpBinder]
        G[BpRefBase] --> H["BpInterface&lt;IFoo&gt;"]
        H --> I["BpFoo (generated)"]
    end

    subgraph "AIDL Interface"
        J[IInterface] --> K[IFoo]
        K --> C
        K --> H
    end

    subgraph "Process Infrastructure"
        L[ProcessState] --> M["Opens /dev/binder<br/>mmaps buffer<br/>handle table"]
        N[IPCThreadState] --> O["Thread-local<br/>mIn / mOut parcels<br/>talkWithDriver()"]
    end
```

---
## 9.4 AIDL 代码生成

源目录：`system/tools/aidl/`

AIDL（Android 接口定义语言，Android Interface Definition Language）是定义 Binder 接口的主要方式。AIDL 编译器将 `.aidl` 文件翻译为 Java、C++、NDK C++ 和 Rust 桩（stub）代码。

### 9.4.1 AIDL 编译器架构

AIDL 编译器是一个处理所有后端目标的单一可执行文件：

```
system/tools/aidl/
├── aidl.cpp                 # Main entry point
├── aidl_language.h          # AST definitions
├── aidl_language_l.ll       # Lexer (flex)
├── aidl_language_y.yy       # Parser (bison)
├── aidl_to_java.cpp         # Java backend
├── aidl_to_java.h
├── aidl_to_cpp.cpp          # C++ backend
├── aidl_to_cpp.h
├── aidl_to_ndk.cpp          # NDK C++ backend
├── aidl_to_ndk.h
├── aidl_to_rust.cpp         # Rust backend
├── aidl_to_rust.h
├── generate_java.cpp        # Java code generation
├── generate_cpp.cpp         # C++ code generation
├── generate_ndk.cpp         # NDK code generation
├── generate_rust.cpp        # Rust code generation
├── aidl_checkapi.cpp        # API compatibility checking
├── aidl_dumpapi.cpp         # API dumping
└── ...
```

```mermaid
flowchart LR
    A[".aidl file"] --> B["Lexer<br/>(flex)"]
    B --> C["Parser<br/>(bison)"]
    C --> D["AST<br/>(AidlDocument)"]
    D --> E{"Backend?"}
    E -->|Java| F["generate_java.cpp"]
    E -->|C++| G["generate_cpp.cpp"]
    E -->|NDK| H["generate_ndk.cpp"]
    E -->|Rust| I["generate_rust.cpp"]
    F --> J["IFoo.java<br/>IFoo.Stub<br/>IFoo.Stub.Proxy"]
    G --> K["IFoo.h<br/>BnFoo.h<br/>BpFoo.h<br/>IFoo.cpp"]
    H --> L["NDK headers<br/>+ sources"]
    I --> M["IFoo.rs"]
```

### 9.4.2 AIDL 语法

一个典型的 AIDL 接口定义：

```aidl
// android/os/IServiceManager.aidl
package android.os;

import android.os.IServiceCallback;

interface IServiceManager {
    // Get a binder by name, blocking if not found
    IBinder getService(String name);

    // Check without blocking
    IBinder checkService(String name);

    // Register a service
    void addService(String name, IBinder service,
                    boolean allowIsolated, int dumpPriority);

    // List registered services
    String[] listServices(int dumpPriority);

    // Register for notifications when a service is added
    void registerForNotifications(String name,
                                  IServiceCallback callback);

    // Check if a service is declared in VINTF manifest
    boolean isDeclared(String name);
}
```

### 9.4.3 AIDL 类型映射

AIDL 类型会根据后端映射为不同的目标类型：

| AIDL 类型 | Java | C++ | Rust |
|-----------|------|-----|------|
| `boolean` | `boolean` | `bool` | `bool` |
| `byte` | `byte` | `int8_t` | `i8` |
| `char` | `char` | `char16_t` | `u16` |
| `int` | `int` | `int32_t` | `i32` |
| `long` | `long` | `int64_t` | `i64` |
| `float` | `float` | `float` | `f32` |
| `double` | `double` | `double` | `f64` |
| `String` | `String` | `String16` | `String` |
| `IBinder` | `IBinder` | `sp<IBinder>` | `SpIBinder` |
| `FileDescriptor` | `FileDescriptor` | `unique_fd` | `OwnedFd` |
| `ParcelFileDescriptor` | `ParcelFileDescriptor` | `ParcelFileDescriptor` | `ParcelFileDescriptor` |
| `T[]` | `T[]` | `vector<T>` | `Vec<T>` |
| `List<T>` | `List<T>` | `vector<T>` | `Vec<T>` |
| `Map` | `Map` | --（不支持） | -- |

C++ 后端辅助代码定义在：

```cpp
// system/tools/aidl/aidl_to_cpp.h
std::string CppNameOf(const AidlTypeSpecifier& type,
                      const AidlTypenames& typenames);
std::string ParcelReadMethodOf(const AidlTypeSpecifier& type,
                               const AidlTypenames& typenames);
std::string ParcelWriteMethodOf(const AidlTypeSpecifier& type,
                                const AidlTypenames& typenames);
```

### 9.4.4 方向说明符：`in`、`out`、`inout`

AIDL 方法的参数可以携带方向说明符，用于控制编组（marshalling）：

```aidl
interface IFoo {
    void process(in ParcelFileDescriptor input,
                 out ParcelFileDescriptor output,
                 inout Bundle data);
}
```

| 方向 | 含义 | 生成的代码 |
|-----------|---------|----------------|
| `in`（默认） | 数据从客户端流向服务端 | 客户端写入，服务端读取 |
| `out` | 数据从服务端流向客户端 | 服务端写入，客户端从回复中读取 |
| `inout` | 数据双向流动 | 客户端写入，服务端读取并写入，客户端读取回复 |

基本类型始终为 `in` 方向。`out` 和 `inout` 说明符仅对可打包（Parcelable）类型、数组及其他非基本类型有效。

### 9.4.5 `oneway` 方法

标记为 `oneway` 的方法属于“发后即忘”——客户端不会等待回复：

```aidl
oneway interface ICallback {
    void onResult(int status);
}
```

在 `oneway` 接口中，所有方法都必须标记为 `oneway`。此外，也可以单独标记单个方法：

```aidl
interface IFoo {
    void syncMethod();              // synchronous
    oneway void asyncNotify(int x); // asynchronous
}
```

Oneway 调用：

- 当驱动将事务入队后立即返回
- 不能向调用方返回值或抛出异常
- 按 Binder 对象串行执行（由驱动排队）
- 在内核中使用 `TF_ONE_WAY` 标志

### 9.4.6 Parcelable（可打包）类型

AIDL 支持结构化 Parcelable 类型：

```aidl
// Structured parcelable (AIDL-defined)
parcelable ConnectionInfo {
    String ipAddress;
    int port;
}

// Unstructured parcelable (Java-only, defined elsewhere)
parcelable Bundle;
```

结构化 Parcelable 在 AIDL 中完全定义，编译器会为所有后端生成完整的序列化代码。非结构化 Parcelable 则是对实现了 `Parcelable` 接口的 Java 类的不透明引用。

### 9.4.7 生成代码：Java

对于接口 `IFoo`，Java 后端会生成：

```
IFoo.java
├── interface IFoo extends android.os.IInterface
├── static class Stub extends android.os.Binder implements IFoo
│   └── static class Proxy implements IFoo
└── static class Default implements IFoo
```

`Stub` 类用于服务端。它的 `onTransact()` 方法负责将传入的打包（Parcel）数据解编组，并分发到相应的方法：

```java
// Generated code (simplified)
@Override
public boolean onTransact(int code, Parcel data, Parcel reply, int flags) {
    switch (code) {
        case TRANSACTION_getService: {
            data.enforceInterface(DESCRIPTOR);
            String _arg0 = data.readString();
            IBinder _result = this.getService(_arg0);
            reply.writeNoException();
            reply.writeStrongBinder(_result);
            return true;
        }
        // ...
    }
    return super.onTransact(code, data, reply, flags);
}
```

`Stub.Proxy` 类用于客户端。每个方法将参数编组到一个 Parcel 中，并调用 `transact()`：

```java
// Generated code (simplified)
@Override
public IBinder getService(String name) throws RemoteException {
    Parcel _data = Parcel.obtain();
    Parcel _reply = Parcel.obtain();
    try {
        _data.writeInterfaceToken(DESCRIPTOR);
        _data.writeString(name);
        mRemote.transact(TRANSACTION_getService, _data, _reply, 0);
        _reply.readException();
        return _reply.readStrongBinder();
    } finally {
        _reply.recycle();
        _data.recycle();
    }
}
```

### 9.4.8 生成代码：C++

C++ 后端生成头文件和实现文件：

```
IFoo.h      - Pure virtual interface
BnFoo.h     - Server-side stub (extends BnInterface<IFoo>)
BpFoo.h     - Client-side proxy (extends BpInterface<IFoo>)
IFoo.cpp    - Implementation of BnFoo::onTransact() and BpFoo methods
```

代码生成上下文定义于：

```cpp
// system/tools/aidl/aidl_to_cpp.h
struct CodeGeneratorContext {
  CodeWriter& writer;
  const AidlTypenames& types;
  const AidlTypeSpecifier& type;
  const string name;
  const bool isPointer;
};
```

生成的 `BpFoo` 方法会调用 `remote()->transact()`：

```cpp
// Generated code (simplified)
::android::binder::Status BpFoo::getService(
        const ::std::string& name,
        ::android::sp<::android::IBinder>* _aidl_return) {
    ::android::Parcel _aidl_data;
    _aidl_data.markForBinder(remoteStrong());
    _aidl_data.writeInterfaceToken(getInterfaceDescriptor());
    _aidl_data.writeUtf8AsUtf16(name);

    ::android::Parcel _aidl_reply;
    ::android::status_t _aidl_ret_status = remote()->transact(
        BnFoo::TRANSACTION_getService, _aidl_data, &_aidl_reply, 0);
    // ...read reply...
}
```

### 9.4.9 生成代码：Rust

Rust 后端生成 AIDL 接口 trait 的实现：

```rust
// Generated code (simplified)
impl IFoo for BpFoo {
    fn getService(&self, name: &str) -> binder::Result<Option<SpIBinder>> {
        let _aidl_data = self.build_parcel_getService(name)?;
        let _aidl_reply = self.binder.submit_transact(
            transactions::getService,
            _aidl_data,
            binder::binder_impl::FLAG_PRIVATE_LOCAL,
        );
        self.read_response_getService(name, _aidl_reply)
    }
}
```

### 9.4.10 NDK 后端与 CPP 后端对比

AIDL 可生成两种不同的 C++ 后端：

**CPP 后端（libbinder）：**

- 链接 `libbinder.so`（平台库）
- 使用 `sp<IBinder>`、`Parcel`、`BBinder`、`BpBinder`
- 仅可用于平台中（不可在 APEX 模块中使用）
- 可访问 libbinder 的所有功能

**NDK 后端（libbinder_ndk）：**

- 链接 `libbinder_ndk.so`（NDK 稳定库）
- 使用 `AIBinder`、`AParcel`、NDK 类型
- 可在 APEX 模块中使用（稳定 ABI）
- 将 libbinder_ndk C API 包装为 C++ 封装
- Rust binder 库底层使用的便是此后端

构建系统根据 `backend` 配置选择具体的后端：

```
aidl_interface {
    name: "android.hardware.foo",
    backend: {
        cpp: {
            enabled: true,   // generates libbinder (platform) code
        },
        ndk: {
            enabled: true,   // generates libbinder_ndk (APEX-safe) code
        },
        java: {
            enabled: true,
        },
        rust: {
            enabled: true,
        },
    },
}
```

对于可能驻留在 APEX 模块中的 HAL 服务，必须使用 NDK 后端。而 system_server 服务通常使用 CPP 后端。

### 9.4.11 枚举与常量声明

AIDL 支持枚举和常量：

```aidl
@Backing(type="int")
enum Status {
    OK = 0,
    ERROR = 1,
    UNAVAILABLE = 2,
}

interface IFoo {
    const int MAX_SIZE = 1024;
    const String DESCRIPTOR = "android.hardware.foo.IFoo";

    Status getStatus();
}
```

`@Backing` 注解用于指定底层整数类型。若不指定，AIDL 枚举的默认底层类型为 `byte`。

### 9.4.12 联合（Union）类型

AIDL 支持带标签的联合类型：

```aidl
union MediaContent {
    String url;
    byte[] rawData;
    ParcelFileDescriptor fileHandle;
}
```

在 C++ 中，这会生成一个带有标签枚举和访问方法的类，同一时刻只有一个变体处于活跃状态。

### 9.4.13 可空类型

AIDL 通过 `@nullable` 注解支持可空的引用类型：

```aidl
interface IFoo {
    @nullable IBinder getOptionalService();
    void process(@nullable String optionalName);
}
```

在 C++ 中，可空类型表示为 `std::optional<T>` 或可空指针。在 Java 中，它们映射为普通的可空引用。在 Rust 中，则映射为 `Option<T>`。

### 9.4.14 注解

AIDL 支持多种影响代码生成的注解：

| 注解 | 适用于 | 效果 |
|-----------|-----------|--------|
| `@nullable` | 参数、返回值 | 允许空值 |
| `@utf8InCpp` | 字符串类型 | 使用 `std::string` 而非 `String16` |
| `@Backing(type=T)` | 枚举 | 指定底层整数类型 |
| `@VintfStability` | 接口、Parcelable | 标记为 VINTF 稳定 |
| `@Hide` | 方法、字段 | 对 SDK 隐藏 |
| `@JavaPassthrough` | 任意 | 将注解透传到 Java |
| `@Enforce("perm")` | 方法 | 生成权限检查 |
| `@PropagateAllowBlocking` | 方法 | 允许 oneway 调用方的阻塞行为 |
| `@SuppressWarnings` | 任意 | 抑制 AIDL 警告 |
| `@JavaOnlyStableParcelable` | Parcelable | 仅限 Java 的稳定 Parcelable |
| `@JavaDefault` | 接口 | 生成默认实现 |
| `@Descriptor` | 接口 | 覆盖接口描述符 |

### 9.4.15 API 版本管理与稳定性

AIDL 支持稳定接口，可跨 Android 版本保持向后兼容。构建系统会跟踪 API 表面：

```
aidl_api/
└── android.os.IServiceManager/
    ├── 1/
    │   └── android/os/IServiceManager.aidl
    ├── 2/
    │   └── android/os/IServiceManager.aidl
    └── current/
        └── android/os/IServiceManager.aidl
```

`aidl_checkapi.cpp` 工具用于验证新版本是否保持向后兼容：

- 只能添加方法（不可移除或重新排序）
- 方法签名不能更改
- Parcelable 字段只能追加
- 枚举值只能新增

### 9.4.16 事务 ID 分配

AIDL 接口中每个方法都会被赋予一个事务码，从 `FIRST_CALL_TRANSACTION` 开始：

```cpp
// system/tools/aidl/aidl_to_cpp.h
std::string GetTransactionIdFor(const std::string& clazz,
                                const AidlMethod& method);
```

方法按声明顺序依次编号：

| 方法 | 事务码 |
|--------|-----------------|
| 第一个方法 | `FIRST_CALL_TRANSACTION + 0` = `1` |
| 第二个方法 | `FIRST_CALL_TRANSACTION + 1` = `2` |
| 第三个方法 | `FIRST_CALL_TRANSACTION + 2` = `3` |
| ... | ... |

正是由于这种顺序编号，AIDL 稳定接口才禁止重新排序方法。

### 9.4.17 AIDL 编译管线

```mermaid
flowchart TD
    A["IFoo.aidl"] --> B["AIDL Compiler"]
    B --> C{"Language"}
    C -->|Java| D["IFoo.java"]
    C -->|CPP| E["IFoo.h + BnFoo + BpFoo + IFoo.cpp"]
    C -->|NDK| F["aidl/IFoo.h + IFoo.cpp (NDK)"]
    C -->|Rust| G["IFoo.rs"]

    D --> H["javac"] --> I["IFoo.class"]
    E --> J["clang++"] --> K["libbinder service"]
    F --> L["clang++ (NDK)"] --> M["APEX module"]
    G --> N["rustc"] --> O["Rust binder service"]

    subgraph "Build System (Soong)"
        P["aidl_interface { }"] --> B
        P --> Q["API freeze / check"]
    end
```

---
## 9.5 服务管理器（servicemanager）

源码目录: `frameworks/native/cmds/servicemanager/`

`servicemanager` 是 Android 中启动的第一个服务。它是所有 Binder 服务的名称服务器：进程按名称注册服务，客户端按名称查找服务。

### 9.5.1 架构概览

```mermaid
graph TD
    subgraph "servicemanager process"
        SM["ServiceManager<br/>(BnServiceManager)"]
        AC["Access Control<br/>(SELinux)"]
        LO["Looper"]
        BC["BinderCallback"]
        CC["ClientCallbackCallback"]
    end

    subgraph "Kernel"
        BD["/dev/binder<br/>(context manager)"]
    end

    subgraph "Server Process"
        SRV["Service Implementation"]
    end

    subgraph "Client Process"
        CLI["Client App"]
    end

    SRV -->|"addService(name, binder)"| BD
    BD -->|"BR_TRANSACTION"| SM
    SM -->|"canAdd() check"| AC

    CLI -->|"getService(name)"| BD
    BD -->|"BR_TRANSACTION"| SM
    SM -->|"canFind() check"| AC
    SM -->|"return binder handle"| BD
    BD -->|"BR_REPLY"| CLI

    LO --> BC
    LO --> CC
```

### 9.5.2 启动时序

`servicemanager` 在引导早期由 init 启动。其 init.rc 配置如下：

```rc
# frameworks/native/cmds/servicemanager/servicemanager.rc
service servicemanager /system/bin/servicemanager
    class core animation
    user system
    group system readproc
    critical
    file /dev/kmsg w
    onrestart setprop servicemanager.ready false
    onrestart restart --only-if-running apexd
    onrestart restart audioserver
    onrestart restart gatekeeperd
    onrestart class_restart --only-enabled main
    onrestart class_restart --only-enabled hal
    onrestart class_restart --only-enabled early_hal
    task_profiles ProcessCapacityHigh
    shutdown critical
```

`critical` 标志表示如果 `servicemanager` 崩溃次数过多，系统将重新启动。`onrestart` 会触发所有依赖服务的重启。

`main()` 函数位于 `main.cpp`：

```cpp
// frameworks/native/cmds/servicemanager/main.cpp (line ~146)
int main(int argc, char** argv) {
    android::base::InitLogging(argv, android::base::KernelLogger);

    const char* driver = argc == 2 ? argv[1] : "/dev/binder";

    sp<ProcessState> ps = ProcessState::initWithDriver(driver);
    ps->setThreadPoolMaxThreadCount(0);
    ps->setCallRestriction(ProcessState::CallRestriction::FATAL_IF_NOT_ONEWAY);

    IPCThreadState::self()->disableBackgroundScheduling(true);

    sp<ServiceManager> manager =
        sp<ServiceManager>::make(std::make_unique<Access>());
    manager->setRequestingSid(true);
    if (!manager->addService("manager", manager,
            false /*allowIsolated*/,
            IServiceManager::DUMP_FLAG_PRIORITY_DEFAULT).isOk()) {
        LOG(ERROR) << "Could not self register servicemanager";
    }

    IPCThreadState::self()->setTheContextObject(manager);
    if (!ps->becomeContextManager()) {
        LOG(FATAL) << "Could not become context manager";
    }

    sp<Looper> looper = Looper::prepare(false /*allowNonCallbacks*/);
    sp<BinderCallback> binderCallback = BinderCallback::setupTo(looper);
    ClientCallbackCallback::setupTo(looper, manager, binderCallback);

    if (!SetProperty("servicemanager.ready", "true")) {
        LOG(ERROR) << "Failed to set servicemanager ready property";
    }

    while(true) {
        looper->pollAll(-1);
    }
}
```

关键初始化步骤：

1. **打开驱动**：通过 `ProcessState::initWithDriver("/dev/binder")` 打开驱动
2. **设置最大线程数为 0** -- servicemanager 使用单线程事件循环
3. **设置 `FATAL_IF_NOT_ONEWAY`** -- servicemanager 绝不可进行阻塞调用
4. **创建 ServiceManager**：传入 `Access` 对象用于 SELinux 检查
5. **启用 SID 请求** (`setRequestingSid(true)`)，使得每次事务都包含调用者的 SELinux 上下文
6. **成为上下文管理器**：通过 `becomeContextManager()` 实现
7. **进入事件循环**：使用 `Looper::pollAll(-1)`

`BinderCallback` 利用 `IPCThreadState::setupPolling()` 获取 binder 驱动的文件描述符，然后将其添加到 `Looper` 中：

```cpp
// frameworks/native/cmds/servicemanager/main.cpp (line ~59)
class BinderCallback : public LooperCallback {
public:
    static sp<BinderCallback> setupTo(const sp<Looper>& looper) {
        sp<BinderCallback> cb = sp<BinderCallback>::make();
        cb->mLooper = looper;

        IPCThreadState::self()->setupPolling(&cb->mBinderFd);
        LOG_ALWAYS_FATAL_IF(cb->mBinderFd < 0,
            "Failed to setupPolling: %d", cb->mBinderFd);

        int ret = looper->addFd(cb->mBinderFd, Looper::POLL_CALLBACK,
                                Looper::EVENT_INPUT, cb, nullptr);
        LOG_ALWAYS_FATAL_IF(ret != 1,
            "Failed to add binder FD to Looper");
        return cb;
    }

    int handleEvent(int, int, void*) override {
        IPCThreadState::self()->handlePolledCommands();
        return 1;  // Continue receiving callbacks.
    }
};
```

### 9.5.3 ServiceManager 类

`ServiceManager` 类继承自 `BnServiceManager`（由 AIDL 生成），并实现了 `DeathRecipient` 接口：

```cpp
// frameworks/native/cmds/servicemanager/ServiceManager.h (line ~41)
class ServiceManager : public os::BnServiceManager,
                       public IBinder::DeathRecipient {
public:
    ServiceManager(std::unique_ptr<Access>&& access);
    ~ServiceManager();

    binder::Status getService(const std::string& name,
                              sp<IBinder>* outBinder) override;
    binder::Status checkService(const std::string& name,
                                sp<IBinder>* outBinder) override;
    binder::Status addService(const std::string& name,
                              const sp<IBinder>& binder,
                              bool allowIsolated,
                              int32_t dumpPriority) override;
    binder::Status listServices(int32_t dumpPriority,
                                std::vector<std::string>* outList) override;
    binder::Status registerForNotifications(
        const std::string& name,
        const sp<IServiceCallback>& callback) override;
    binder::Status isDeclared(const std::string& name,
                              bool* outReturn) override;
    // ...

    void binderDied(const wp<IBinder>& who) override;

private:
    struct Service {
        sp<IBinder> binder;         // not null
        bool allowIsolated;
        int32_t dumpPriority;
        bool hasClients = false;
        bool guaranteeClient = false;
        Access::CallingContext ctx;  // process that registered this
        ssize_t getNodeStrongRefCount();
        ~Service();
    };

    using ServiceMap = std::map<std::string, Service>;
    ServiceMap mNameToService;
    // ...
    std::unique_ptr<Access> mAccess;
};
```

### 9.5.4 服务注册（addService）

当服务端进程调用 `addService()` 时：

```cpp
// frameworks/native/cmds/servicemanager/ServiceManager.cpp (line ~512)
Status ServiceManager::addService(const std::string& name,
                                  const sp<IBinder>& binder,
                                  bool allowIsolated,
                                  int32_t dumpPriority) {
    SM_PERFETTO_TRACE_FUNC(PERFETTO_TE_PROTO_FIELDS(
            PERFETTO_TE_PROTO_FIELD_CSTR(kProtoServiceName, name.c_str())));

    auto ctx = mAccess->getCallingContext();

    // Security: Only system UIDs can register services
    if (multiuser_get_app_id(ctx.uid) >= AID_APP) {
        return Status::fromExceptionCode(Status::EX_SECURITY,
            "App UIDs cannot add services.");
    }

    // SELinux: Check if this caller can add this service name. canAddService()
    // also resolves whether the name is fronted by an RPC Accessor (see 9.5.5).
    std::optional<std::string> accessorName;
    if (auto status = canAddService(ctx, name, &accessorName);
            !status.isOk()) {
        return status;
    }

    if (binder == nullptr) {
        return Status::fromExceptionCode(Status::EX_ILLEGAL_ARGUMENT,
            "Null binder.");
    }

    if (!isValidServiceName(name)) {
        return Status::fromExceptionCode(Status::EX_ILLEGAL_ARGUMENT,
            "Invalid service name.");
    }

#ifndef VENDORSERVICEMANAGER
    // VINTF: For HAL services, verify VINTF manifest declaration. The vendor
    // service manager is compiled with VENDORSERVICEMANAGER and skips this.
    if (!meetsDeclarationRequirements(ctx, binder, name)) {
        return Status::fromExceptionCode(Status::EX_ILLEGAL_ARGUMENT,
            "VINTF declaration error.");
    }
#endif  // !VENDORSERVICEMANAGER

    // Register for death notification to clean up when server dies
    if (binder->remoteBinder() != nullptr &&
        binder->linkToDeath(sp<ServiceManager>::fromExisting(this)) != OK) {
        return Status::fromExceptionCode(Status::EX_ILLEGAL_STATE,
            "Couldn't linkToDeath.");
    }

    // Store the service (mNameToService[name] = Service{...})
    // and notify any processes waiting via registerForNotifications().
    // ...
    return Status::ok();
}
```

函数体被 `SM_PERFETTO_TRACE_FUNC` 包裹，因此每次 `addService`、`getService`、`checkService` 调用都会在 `servicemanager` 的 Perfetto 轨道上生成一条切片记录（参见 9.10.2）。`#ifndef VENDORSERVICEMANAGER` 防护意义重大：框架 servicemanager 和供应商 servicemanager 是**完全相同的二进制文件**，只是编译了两次，且只有框架构建版本会强制校验 VINTF 声明。

服务名称校验非常严格：

```cpp
// frameworks/native/cmds/servicemanager/ServiceManager.cpp (line ~494)
bool isValidServiceName(const std::string& name) {
    if (name.size() == 0) return false;
    if (name.size() > 127) return false;

    for (char c : name) {
        if (c == '_' || c == '-' || c == '.' || c == '/') continue;
        if (c >= 'a' && c <= 'z') continue;
        if (c >= 'A' && c <= 'Z') continue;
        if (c >= '0' && c <= '9') continue;
        return false;
    }
    return true;
}
```

### 9.5.5 服务查找（getService / checkService）

```cpp
// frameworks/native/cmds/servicemanager/ServiceManager.cpp (line ~395)
Status ServiceManager::getService(const std::string& name,
                                  sp<IBinder>* outBinder) {
    *outBinder = tryGetBinder(name, true).service;
    return Status::ok();
}

Status ServiceManager::checkService(const std::string& name,
                                    sp<IBinder>* outBinder) {
    *outBinder = tryGetBinder(name, false).service;
    return Status::ok();
}
```

区别在于：`getService()` 传递 `startIfNotFound=true`，若服务未运行则尝试通过 init 启动它。`checkService()` 则立即返回（未找到时返回 null）。

基本的 `getService` / `checkService` 仅返回一个原始的 `IBinder`。现代客户端通常调用功能更丰富的 `getService2` / `checkService2` 变体，它们会返回一个 `os::Service` 联合体（`frameworks/native/cmds/servicemanager/ServiceManager.cpp:431`）：

```cpp
os::Service ServiceManager::tryGetService(const std::string& name,
                                          bool startIfNotFound) {
    std::optional<std::string> accessorName;
#ifndef VENDORSERVICEMANAGER
    accessorName = getVintfAccessorName(name);
#endif
    if (accessorName.has_value()) {
        // The service lives behind an RPC Accessor (e.g. inside a VM).
        // Return the Accessor binder, not the service itself.
        auto ctx = mAccess->getCallingContext();
        if (!mAccess->canFind(ctx, name)) {
            return os::Service::make<os::Service::Tag::accessor>(nullptr);
        }
        return os::Service::make<os::Service::Tag::accessor>(
                tryGetBinder(*accessorName, startIfNotFound).service);
    } else {
        return os::Service::make<os::Service::Tag::serviceWithMetadata>(
                tryGetBinder(name, startIfNotFound));
    }
}
```

`os::Service` 标记联合体是 Android 17 中服务管理器传递**普通本地 binder** 或 **RPC 访问器（Accessor）** 的方式，后者用于让客户端建立到内核 Binder 不可用环境（例如受保护的虚拟机内部）中的服务的 socket 连接。Accessor 路径在 9.9.10 节中说明。

### 9.5.6 SELinux 访问控制

服务管理器的每一次操作都经过 SELinux 检查：

```cpp
// frameworks/native/cmds/servicemanager/Access.cpp (line ~130)
bool Access::canFind(const CallingContext& ctx, const std::string& name) {
    return actionAllowedFromLookup(ctx, name, "find");
}

bool Access::canAdd(const CallingContext& ctx, const std::string& name) {
    return actionAllowedFromLookup(ctx, name, "add");
}

bool Access::canList(const CallingContext& ctx) {
    return actionAllowed(ctx, mThisProcessContext, "list", "service_manager");
}
```

实际检查使用了 `selinux_check_access()`：

```cpp
// frameworks/native/cmds/servicemanager/Access.cpp (line ~142)
bool Access::actionAllowed(const CallingContext& sctx, const char* tctx,
                           const char* perm, const std::string& tname) {
    const char* tclass = "service_manager";

    AuditCallbackData data = {
        .context = &sctx,
        .tname = &tname,
    };

    return 0 == selinux_check_access(sctx.sid.c_str(), tctx, tclass, perm,
        reinterpret_cast<void*>(&data));
}
```

调用方的上下文从 `IPCThreadState` 获取：

```cpp
// frameworks/native/cmds/servicemanager/Access.cpp (line ~113)
Access::CallingContext Access::getCallingContext() {
    IPCThreadState* ipc = IPCThreadState::self();
    const char* callingSid = ipc->getCallingSid();
    pid_t callingPid = ipc->getCallingPid();

    return CallingContext {
        .debugPid = callingPid,
        .uid = ipc->getCallingUid(),
        .sid = callingSid ? std::string(callingSid)
                          : getPidcon(callingPid),
    };
}
```

### 9.5.7 VINTF 清单（manifest）集成

对于 HAL 服务，`servicemanager` 会验证该服务是否已在 VINTF 清单中声明：

```cpp
// frameworks/native/cmds/servicemanager/ServiceManager.cpp (line ~342)
static bool meetsDeclarationRequirements(const Access::CallingContext& ctx,
                                         const sp<IBinder>& binder,
                                         const std::string& name) {
    if (!Stability::requiresVintfDeclaration(binder)) {
        return true;
    }
    return isVintfDeclared(ctx, name);
}
```

这确保了 HAL 服务已在设备清单文件中正确声明，防止临时注册服务。

### 9.5.8 客户端回调支持

Servicemanager 包含一个基于定时器的系统，用于跟踪服务是否有活跃客户端（用于惰性服务）：

```cpp
// frameworks/native/cmds/servicemanager/main.cpp (line ~92)
class ClientCallbackCallback : public LooperCallback {
    // Fires every 5 seconds
    int handleEvent(int fd, int, void*) override {
        uint64_t expirations;
        int ret = read(fd, &expirations, sizeof(expirations));
        mManager->handleClientCallbacks();
        mBinderCallback->repoll();
        return 1;
    }
};
```

### 9.5.9 dumpsys 集成

`dumpsys` 命令行工具与 servicemanager 通信以列举服务并转储其状态。当你运行：

```bash
adb shell dumpsys activity
```

其流程为：

1. 调用 `servicemanager.getService("activity")` 获取 ActivityManager 的 binder
2. 在该 binder 上调用 `IBinder::DUMP_TRANSACTION`
3. 服务将其状态写入提供的文件描述符

`listServices()` 调用在 servicemanager 中返回按转储优先级过滤后的服务列表：

```cpp
// From ServiceManager.h
binder::Status listServices(int32_t dumpPriority,
                            std::vector<std::string>* outList) override;
```

转储优先级允许 `dumpsys` 优先转储关键服务：

```cpp
static const int DUMP_FLAG_PRIORITY_CRITICAL = 1 << 0;
static const int DUMP_FLAG_PRIORITY_HIGH     = 1 << 1;
static const int DUMP_FLAG_PRIORITY_NORMAL   = 1 << 2;
static const int DUMP_FLAG_PRIORITY_DEFAULT  = 1 << 3;
```

### 9.5.10 服务注册流程（完整）

```mermaid
sequenceDiagram
    participant SP as Server Process
    participant BD as /dev/binder
    participant SM as servicemanager
    participant SE as SELinux

    SP->>BD: ProcessState::initWithDriver("/dev/binder")
    Note over SP: Opens /dev/binder, mmaps buffer

    SP->>SP: Create MyService : BnMyService
    SP->>BD: transact(handle=0, addService)<br/>name="my.service", binder=MyService
    BD->>SM: BR_TRANSACTION (addService)

    SM->>SM: getCallingContext()<br/>Extract UID, PID, SID
    SM->>SE: selinux_check_access(sid, "add", "my.service")
    SE-->>SM: ALLOWED

    SM->>SM: isValidServiceName("my.service") = true
    SM->>SM: meetsDeclarationRequirements() = true
    SM->>SM: linkToDeath(MyService)
    SM->>SM: mNameToService["my.service"] = Service{binder}
    SM->>SM: Notify registered callbacks

    SM->>BD: BC_REPLY (Status::ok())
    BD->>SP: BR_REPLY (success)

    SP->>SP: ProcessState::startThreadPool()
    SP->>SP: IPCThreadState::joinThreadPool()
    Note over SP: Ready to receive transactions
```

### 9.5.11 服务查找流程（完整）

```mermaid
sequenceDiagram
    participant CP as Client Process
    participant BD as /dev/binder
    participant SM as servicemanager
    participant SE as SELinux
    participant SP as Server Process

    CP->>CP: defaultServiceManager()
    Note over CP: Gets BpServiceManager for handle 0

    CP->>BD: transact(handle=0, getService)<br/>name="my.service"
    BD->>SM: BR_TRANSACTION (getService)

    SM->>SM: getCallingContext()
    SM->>SE: selinux_check_access(sid, "find", "my.service")
    SE-->>SM: ALLOWED

    SM->>SM: lookup mNameToService["my.service"]
    SM->>SM: Found! Get binder handle

    SM->>BD: BC_REPLY (binder handle for my.service)
    BD->>CP: BR_REPLY (handle=N for my.service)

    Note over CP: ProcessState::getStrongProxyForHandle(N)
    Note over CP: Creates BpBinder(N)
    Note over CP: interface_cast<IMyService>(binder)<br/>Returns BpMyService

    CP->>BD: transact(handle=N, myMethod, data)
    BD->>SP: BR_TRANSACTION (myMethod, data)
    SP->>SP: BnMyService::onTransact() -> myMethod()
    SP->>BD: BC_REPLY (result)
    BD->>CP: BR_REPLY (result)
```

### 9.5.12 vndservicemanager

供应商服务管理器是使用不同编译标志构建的同一个二进制文件：

```rc
# frameworks/native/cmds/servicemanager/vndservicemanager.rc
service vndservicemanager /vendor/bin/vndservicemanager /dev/vndbinder
    class core
    user system
    group system readproc
    file /dev/kmsg w
    task_profiles ServiceCapacityLow
    onrestart class_restart main
    onrestart class_restart hal
    onrestart class_restart early_hal
    shutdown critical
```

它使用 `/dev/vndbinder` 而非 `/dev/binder`，为供应商服务创建了完全独立的命名空间。VNDK（供应商原生开发套件）构建配置确保供应商库默认使用 `/dev/vndbinder`——关于 `kDefaultDriver` 的选择请参见 §9.1.7。

### 9.5.13 LazyServiceRegistrar

对于那些只应在有客户端时才运行的服务，Android 提供了 `LazyServiceRegistrar`：

```cpp
// frameworks/native/libs/binder/include/binder/LazyServiceRegistrar.h
class LazyServiceRegistrar {
public:
    static LazyServiceRegistrar& getInstance();

    status_t registerService(
        const sp<IBinder>& service,
        const std::string& name = "default",
        bool allowIsolated = false,
        int dumpFlags = IServiceManager::DUMP_FLAG_PRIORITY_DEFAULT);

    void forcePersist(bool persist);

    void setActiveServicesCallback(
        const std::function<bool(bool)>& activeServicesCallback);

    bool tryUnregister();
    void reRegister();
};
```

当所有客户端断开连接时，惰性服务会关闭。当有客户端请求该服务时，init 会重新启动它。这用于空闲时保持运行成本较高的 HAL 服务。

### 9.5.14 waitForService 与高效轮询

获取服务的推荐方式是使用 `waitForService`，它通过 `registerForNotifications` 高效阻塞，而不是轮询：

```cpp
// frameworks/native/libs/binder/include/binder/IServiceManager.h
template<typename INTERFACE>
sp<INTERFACE> waitForService(const String16& name) {
    const sp<IServiceManager> sm = defaultServiceManager();
    return interface_cast<INTERFACE>(sm->waitForService(name));
}
```

对于 VINTF 声明的服务：

```cpp
template<typename INTERFACE>
sp<INTERFACE> waitForVintfService(
        const String16& instance = String16("default")) {
    return waitForDeclaredService<INTERFACE>(
        INTERFACE::descriptor + String16("/") + instance);
}
```

---
## 9.6 hwservicemanager 与 HIDL Binder

源目录：`system/hwservicemanager/`

HAL 域（`/dev/hwbinder`）及其上下文管理器 `hwservicemanager` 是 §9.1.7 中介绍的三个 Binder 域中的第二个。本节涵盖 HIDL ABI、向 `/dev/binder` 上的 AIDL 迁移以及相关的供应商域部分（`vndservicemanager`、直通式 HAL（Passthrough HALs））。

### 9.6.1 hwservicemanager

`hwservicemanager` 管理 `/dev/hwbinder` 上的 HIDL 服务：

```rc
# system/hwservicemanager/hwservicemanager.rc
service hwservicemanager /system/system_ext/bin/hwservicemanager
    user system
    disabled
    group system readproc
    critical
    onrestart setprop hwservicemanager.ready false
    onrestart class_restart --only-enabled main
    onrestart class_restart --only-enabled hal
    onrestart class_restart --only-enabled early_hal
    task_profiles ServiceCapacityLow HighPerformance
    class animation
    shutdown critical
```

注意 `disabled` 关键字 —— 在已将全部 HAL 迁移到 AIDL 的较新设备上，`hwservicemanager` 根本不会启动。

`hwservicemanager` 使用 HIDL `IServiceManager` 接口：

```cpp
// system/hwservicemanager/ServiceManager.h
struct ServiceManager : public V1_2::IServiceManager,
                        hidl_death_recipient {
    Return<sp<IBase>> get(const hidl_string& fqName,
                          const hidl_string& name) override;
    Return<bool> add(const hidl_string& name,
                     const sp<IBase>& service) override;
    Return<Transport> getTransport(const hidl_string& fqName,
                                   const hidl_string& name);
    Return<void> list(list_cb _hidl_cb) override;
    Return<void> listByInterface(const hidl_string& fqInstanceName,
                                 listByInterface_cb _hidl_cb) override;
    Return<bool> registerForNotifications(
        const hidl_string& fqName,
        const hidl_string& name,
        const sp<IServiceNotification>& callback) override;
    // ...
};
```

### 9.6.2 HIDL 与 AIDL 对比

| 特性 | HIDL | AIDL |
|---------|------|------|
| 传输方式 | `/dev/hwbinder` | `/dev/binder` 或 `/dev/vndbinder` |
| 服务命名 | `package@version::IInterface/instance` | `package.IInterface/instance` |
| 版本控制 | 包级别（`@1.0`、`@1.1`） | 方法级别（仅追加） |
| 语言支持 | C++、Java | C++、Java、NDK C++、Rust |
| 状态 | **已弃用** | 活跃，推荐使用 |
| 直通模式 | 支持 | 不适用 |

HIDL 使用完全限定名称（FQN），例如：
```
android.hardware.camera.provider@2.4::ICameraProvider/internal/0
```

AIDL 使用点分隔的名称：
```
android.hardware.camera.provider.ICameraProvider/internal/0
```

### 9.6.3 从 HIDL 到 AIDL 的迁移

从 Android 13 开始，所有新的 HAL 接口都必须使用 AIDL。现有的 HIDL 接口正逐步在后续版本中迁移到 AIDL。迁移路径：

1. 在 `hardware/interfaces/` 中定义新的 AIDL 接口
2. 使用 AIDL 实现服务
3. 向 `servicemanager` 注册，而非 `hwservicemanager`
4. 将 VINTF 清单从 `hidl` 格式更新为 `aidl` 格式
5. 最终移除 HIDL 接口

已从 HIDL 迁移到 AIDL 的服务会使用 `/dev/binder` 并向常规的 `servicemanager` 注册，但其名称会根据 VINTF 清单进行验证。

### 9.6.4 直通式 HAL（Passthrough HALs）

HIDL 支持“直通”模式，在该模式下，HAL 会以共享库的形式直接加载到客户端进程中（无需 IPC）。这用于性能关键的 HAL，例如图形 HAL。AIDL 不支持直通模式——所有通信均通过 Binder IPC 完成。直通功能被直接的 dlopen 机制取代：

```cpp
// frameworks/native/libs/binder/include/binder/IServiceManager.h
void* openDeclaredPassthroughHal(const String16& interface,
                                 const String16& instance, int flag);
```

---
## 9.7 Binder 内部机制：深度解析

本节将详细剖析 `libbinder` 内部的数据流和状态机，面向需要理解 Binder 事务确切代码路径的内核与框架开发者。

### 9.7.1 writeTransactionData 函数

此函数负责格式化传出的 Binder 事务数据：

```c++
status_t IPCThreadState::writeTransactionData(int32_t cmd, uint32_t binderFlags,
    int32_t handle, uint32_t code, const Parcel& data, status_t* statusBuffer)
{
    binder_transaction_data tr;

    tr.target.ptr = 0;
    tr.target.handle = handle;
    tr.code = code;
    tr.flags = binderFlags;
    tr.flags |= TF_ACCEPT_FDS;  // IPCThreadState 总是设置此标志
    tr.data_size = data.ipcDataSize();
    tr.data.ptr.buffer = data.ipcData();
    tr.offsets_size = data.ipcObjectsCount() * sizeof(binder_size_t);
    tr.data.ptr.offsets = data.ipcObjects();

    cmd |= ((uint32_t)mCallingPid << 16);
    mOut.writeInt32(cmd);
    mOut.write(&tr, sizeof(tr));

    return NO_ERROR;
}
```

请注意，`sender_pid` 和 `sender_euid` 被设为 0 —— 内核驱动会用实际值填充它们。

### 9.7.2 executeCommand 函数（BR_TRANSACTION）

当服务端收到 Binder 事务时，`executeCommand()` 会处理 `BR_TRANSACTION` 命令。这是最复杂的情况：

```c++
case BR_TRANSACTION:
{
    binder_transaction_data_secctx tr_secctx;
    binder_transaction_data* tr = &tr_secctx.transaction_data;

    if (mIn.read(&tr_secctx, sizeof(tr_secctx)) != NO_ERROR) {
        return FAILED_TRANSACTION;
    }

    Parcel buffer;
    buffer.ipcSetDataReference(
        reinterpret_cast<const uint8_t*>(tr->data.ptr.buffer),
        tr->data_size,
        reinterpret_cast<const binder_size_t*>(tr->data.ptr.offsets),
        tr->offsets_size / sizeof(binder_size_t),
        freeBuffer, this);

    const void* origServingStackPointer = mServingStackPointer;
    mServingStackPointer = __builtin_frame_address(0);

    const pid_t origPid = mCallingPid;
    const uid_t origUid = mCallingUid;
    const char* origSid = mCallingSid;

    mCallingPid = tr->sender_pid;
    mCallingUid = tr->sender_euid;
    mCallingSid = tr_secctx.secctx ? tr_secctx.secctx : origSid;

    // ... (错误处理与 Parcel 非空检查)

    int curPrio = getpriority(PRIO_PROCESS, mMyThreadId);
    if (gDisableBackgroundScheduling) {
        // ...
    }

    Parcel reply;
    status_t error;
    if (tr->target.ptr) {
        bool allowNested = !(tr->flags & TF_CLEAR_BUF);
        if (mIsFinalThreadModel && !gBinderSupportsMultithreaded) {
            allowNested = false;
        }
        sp<BBinder> b((BBinder*)tr->cookie);
        error = b->transact(tr->code, buffer, &reply, tr->flags, allowNested);
    } else {
        error = the_context_object->transact(tr->code, buffer, &reply, tr->flags);
    }

    if ((tr->flags & TF_ONE_WAY) == 0) {
        if (error < NO_ERROR) reply.setError(error);
        sendReply(reply, (tr->flags & TF_CLEAR_BUF) ? 0 : 1);
    }

    mCallingPid = origPid;
    mCallingUid = origUid;
    mCallingSid = origSid;
    mServingStackPointer = origServingStackPointer;

    if (!(tr->target.ptr && tr->cookie)) {
        return error;
    }
}
break;
```

关键点：

1.  **身份信息设置：** 调用者的 PID、UID 和 SELinux SID 从事务数据中提取并存储在线程局部状态中。这就是 `getCallingPid()`、`getCallingUid()` 以及 `getCallingSid()` 返回的值。
2.  **强引用获取：** 在调用 `BBinder` 之前，代码会尝试将弱引用提升为强引用。这用于处理 `BBinder` 可能正在被销毁的竞态条件。
3.  **缓冲区管理：** 在发送回复之前，回复缓冲区被清空（`buffer.setDataSize(0)`），以避免竞态条件 —— 即客户端在原始缓冲区被释放之前就收到回复并发出另一个事务。
4.  **上下文管理器分发：** 当 `tr.target.ptr` 为空时，事务被导向上下文管理器（`the_context_object`），也就是 `servicemanager`。

引用计数相关的命令也在 `executeCommand()` 中处理：

```c++
case BR_INCREFS:
case BR_ACQUIRE:
case BR_RELEASE:
case BR_DECREFS:
{
    const bool isIncRefs = (cmd == BR_INCREFS);
    const bool isAcquire = (cmd == BR_ACQUIRE);

    void* ptr;
    uint32_t cookie;
    if (mIn.read(&ptr, sizeof(ptr)) != NO_ERROR ||
        mIn.read(&cookie, sizeof(cookie)) != NO_ERROR) {
        return FAILED_TRANSACTION;
    }

    if (isIncRefs || isAcquire) {
        // 增加引用
        if (isIncRefs) {
            weakref_type* refs = (weakref_type*)((uint8_t*)ptr + ...);
            refs->incWeak(mIn.dataAvail() == 0 ? nullptr : this);
        }
    } else {
        // 将待解除引用的操作排队
        if (isAcquire) {
            mPendingStrongDerefs.push(ptr);
        } else {
            mPendingWeakDerefs.push(ptr);
        }
    }
}
break;
```

注意，`BR_RELEASE` 和 `BR_DECREFS` 并不会立即减少引用计数。相反，它们被放入 `mPendingStrongDerefs` 和 `mPendingWeakDerefs` 队列，稍后由 `processPendingDerefs()` 处理。这样可以避免潜在的死锁，并确保线程在忙于处理驱动命令时不会运行析构函数。

### 9.7.3 BBinder::transact 与模板方法模式

当事务到达 `BBinder` 时，`transact()` 方法（标记为 `final`）处理元事务并委托给 `onTransact()`：

```c++
status_t BBinder::transact(
    uint32_t code, const Parcel& data, Parcel* reply, uint32_t flags)
{
    // 确保稳定性检查通过
    status_t status = NO_ERROR;
    if (isRemoteBinder()) {
        // 远程 Binder —— 这不常用于 BBinder
    }

    if (code == PING_TRANSACTION) {
        reply->writeInt32(0);
        return NO_ERROR;
    } else if (code == INTERFACE_TRANSACTION) {
        reply->writeString16(getInterfaceDescriptor());
        return NO_ERROR;
    }

    return onTransact(code, data, reply, flags);
}
```

AIDL 生成的 `BnFoo::onTransact()` 负责将事务分发给对应的接口方法。

### 9.7.4 BBinder::Extras 与延迟初始化模式

`BBinder` 对其 “Extras” 使用延迟初始化 —— Extras 是大多数 Binder 对象用不到的可选元数据：

```c++
class BBinder : public IBinder {
    // ...
    struct Extras {
        char mSchedPolicy;
        int mSchedPriority;
        wp<IBinder> mRecordingTarget;
        // ...
    };
    std::atomic<Extras*> mExtras;

    Extras* getOrCreateExtras() {
        Extras* e = mExtras.load(std::memory_order_acquire);
        if (!e) {
            e = new Extras;
            Extras* expected = nullptr;
            if (!mExtras.compare_exchange_strong(expected, e,
                    std::memory_order_release, std::memory_order_relaxed)) {
                delete e;
                e = expected;
            }
        }
        return e;
    }
};
```

`Extras` 指针以 `std::atomic<Extras*>` 存储，并在首次访问时通过 `getOrCreateExtras()` 分配。这使得 `BBinder` 基类保持较小（LP64 下为 40 字节），因为大多数 Binder 对象从不使用扩展、自定义调度或录制功能。

### 9.7.5 waitForResponse 循环（续）

发送事务后，线程进入循环等待回复：

```c++
status_t IPCThreadState::waitForResponse(Parcel* reply, status_t* acquireResult)
{
    while (1) {
        if ((err = talkWithDriver()) < NO_ERROR) break;
        // ...
        cmd = (uint32_t)(*out);
        switch (cmd) {
            case BR_TRANSACTION_COMPLETE: ... break;
            case BR_DEAD_REPLY: ... break;
            case BR_FAILED_REPLY: ... break;
            case BR_ACQUIRE_RESULT: ... break;
            case BR_REPLY:
                // 收到回复
                goto finish;
            case BR_FROZEN_REPLY:
                if (enableFrozenObjectErrorCode()) {
                    err = FROZEN_OBJECT;
                    goto finish;
                }
                // 否则：回退到 FAILED_TRANSACTION
                [[fallthrough]];
            default:
                err = executeCommand(cmd);
                if (err != NO_ERROR) goto finish;
                break;
        }
    }
    // ...
}
```

`default` 分支很重要：在等待回复期间，线程可能会从驱动收到其他命令（如死亡通知 `BR_DEAD_BINDER` 或嵌套的 `BR_TRANSACTION` 调用）。这些由 `executeCommand()` 处理。

`BR_FROZEN_REPLY` 分支值得仔细分析。当目标进程处于 freezer cgroup（即被缓存的 App）而无法处理同步事务时，内核会返回此命令。过去，`libbinder` 会将其折叠为通用的 `FAILED_TRANSACTION` 状态，导致调用者无法区分真正的失败。Android 17 将两者分开：当编译时标志 `android.os.binder.flags.enable_frozen_object_error` 被置位时，辅助函数 `enableFrozenObjectErrorCode()` 返回 `true`，此时 `waitForResponse()` 会将 `BR_FROZEN_REPLY` 映射为专用的 `FROZEN_OBJECT` 状态码（代码位于 `frameworks/native/libs/binder/IPCThreadState.cpp:105`，标志定义见 `frameworks/native/libs/binder/flags.aconfig`）。`FROZEN_OBJECT` 在 `system/core/libutils/include/utils/Errors.h:72` 中被定义为 `UNKNOWN_ERROR + 9`。该标志是 `is_fixed_read_only` 的，因此会编译为常量，无用分支被优化删除。这使得调用者可以在目标解冻后重试，而不是将暂时冻结视为硬错误。

### 9.7.6 嵌套事务

Binder 支持可重入调用。如果进程 A 调用进程 B，B 在处理 A 请求期间又回调到 A，驱动会将回调传递给 A 中正在等待 B 回复的同一条线程。这在 `waitForResponse()` 中通过 `default` 分支调用 `executeCommand()` 来检测。

```mermaid
sequenceDiagram
    participant A as Process A (Thread T1)
    participant Driver as Binder Driver
    participant B as Process B (Thread T2)

    A->>Driver: BC_TRANSACTION (to B)
    Driver->>B: BR_TRANSACTION
    Note over B: B calls back to A
    B->>Driver: BC_TRANSACTION (to A)
    Driver->>A: BR_TRANSACTION (nested in T1)
    Note over A: T1 handles nested call
    A->>Driver: BC_REPLY (to B)
    Driver->>B: BR_REPLY (nested reply)
    Note over B: B finishes original request
    B->>Driver: BC_REPLY (to A)
    Driver->>A: BR_REPLY (original reply)
```

### 9.7.7 Binder 上下文对象（句柄 0）

句柄 0 是特殊的 —— 它总是指代上下文管理器（`servicemanager`）。当进程首次需要与 `servicemanager` 通信时，会调用：

```c++
sp<IServiceManager> defaultServiceManager()
{
    if (gDefaultServiceManager != nullptr) return gDefaultServiceManager;

    {
        AutoMutex _l(gDefaultServiceManagerLock);
        while (gDefaultServiceManager == nullptr) {
            gDefaultServiceManager = interface_cast<IServiceManager>(
                ProcessState::self()->getContextObject(nullptr));
            if (gDefaultServiceManager == nullptr)
                sleep(1);
        }
    }
    return gDefaultServiceManager;
}
```

`getStrongProxyForHandle(0)` 路径有特殊处理 —— 它会发送一个 `PING_TRANSACTION` 以确保上下文管理器处于活动状态，然后再创建代理：

```c++
sp<IBinder> ProcessState::getStrongProxyForHandle(int32_t handle)
{
    sp<IBinder> result;
    // ...
    if (handle == 0) {
        Parcel data;
        status_t status = IPCThreadState::self()->transact(
            0, PING_TRANSACTION, data, nullptr, 0);
        if (status == DEAD_OBJECT)
            return nullptr;
    }
    // ...
    return result;
}
```

### 9.7.8 稳定性强制检查

`Stability` 类确保 Binder 对象不会在不兼容的域之间使用：

```c++
enum class Stability : int8_t {
    UNDECLARED = 0,
    VINTF = 1,
    SYSTEM = 2,
    VENDOR = 3,
};

class Stability {
public:
    static constexpr bool check(const Stability& provided, const Stability& required) {
        if (provided == Stability::UNDECLARED || required == Stability::UNDECLARED) return true;
        return provided >= required;
    }
};
```

`VINTF` 稳定的 Binder 可以跨框架/供应商边界使用。`SYSTEM` 稳定的 Binder 只能在 System 分区内使用。这可以防止跨分区意外使用不稳定的接口。

### 9.7.9 Parcel 内部结构

`Parcel` 类管理一个扁平的字节缓冲区，并配有一个“对象”数组，用于跟踪内嵌的 Binder 引用和文件描述符：

```c++
class Parcel {
    uint8_t* mData;
    size_t mDataSize;
    size_t mDataCapacity;
    binder_size_t* mObjects;
    size_t mObjectsSize;
    size_t mObjectsCapacity;
    // ...
};
```

当内核驱动拷贝 `Parcel` 时，会遍历该对象数组以：

- 将 Binder 节点引用转换为句柄（反之亦然）
- 将文件描述符复制到目标进程
- 维护 Binder 节点的引用计数

### 9.7.10 ProcessState 构造函数

`ProcessState` 的完整初始化会打开驱动并执行 mmap：

```c++
ProcessState::ProcessState(const char* driver)
    : mDriverName(String8(driver))
    , mDriverFD(open_driver(driver))
    , mVMStart(MAP_FAILED)
    , mThreadPool(0)
    , mThreadPoolStarted(false)
    , mThreadPoolIsAvailable(false)
    , mExecutingThreadsCount(0)
    , mMaxThreads(DEFAULT_MAX_BINDER_THREADS)
    , mStarvationStartTimeMs(0)
{
    if (mDriverFD >= 0) {
        // mmap Binder，提供内核可直接写入的只读缓冲区
        mVMStart = mmap(0, BINDER_VM_SIZE, PROT_READ, MAP_PRIVATE | MAP_NORESERVE,
                        mDriverFD, 0);
        if (mVMStart == MAP_FAILED) {
            close(mDriverFD);
            mDriverFD = -1;
        }
    }
}
```

该缓冲区仅以 `PROT_READ` 映射 —— 只有内核可以写入。

### 9.7.11 Binder 缓存

AOSP 近期的版本包含一个 `BinderCacheWithInvalidation`，用于缓存服务查找结果，避免重复往返 `servicemanager`：

```c++
template<typename InterfaceType>
class BinderCacheWithInvalidation {
    sp<InterfaceType> getService(const String16& name) {
        auto it = mCache.find(name);
        if (it != mCache.end()) {
            if (it->second.isAlive()) {
                return it->second.promote();
            }
            mCache.erase(it);
        }
        sp<InterfaceType> service = waitForService(name);
        if (service != nullptr) {
            auto recipient = sp<ServiceDeathRecipient>::make(this, name);
            service->linkToDeath(recipient);
            mCache[name] = service;
        }
        return service;
    }
    // ...
};
```

此缓存会在目标服务死亡时自动使条目失效（通过 `linkToDeath`）。由于 `getService()` 调用极其频繁，这是一项重要的性能优化。

### 9.7.12 defaultServiceManager() 单例

`defaultServiceManager()` 函数返回一个缓存的 Service Manager 引用：

```c++
sp<IServiceManager> defaultServiceManager()
{
    if (gDefaultServiceManager != nullptr) return gDefaultServiceManager;

    {
        AutoMutex _l(gDefaultServiceManagerLock);
        while (gDefaultServiceManager == nullptr) {
            gDefaultServiceManager = interface_cast<IServiceManager>(
                ProcessState::self()->getContextObject(nullptr));
            if (gDefaultServiceManager == nullptr)
                sleep(1);
        }
    }
    return gDefaultServiceManager;
}
```

此调用会阻塞直到 Service Manager 可用，并带有 1 秒的重试循环。这就是为什么可以在启动早期安全地调用 `defaultServiceManager()` —— 它会一直等待 `servicemanager` 启动。

### 9.7.13 Flat Binder Objects

当 Binder 引用被序列化到 `Parcel` 中时，它会以一个 `flat_binder_object` 的形式写入：

```c++
struct flat_binder_object {
    __u32 type;
    __u32 flags;
    union {
        binder_uintptr_t binder;   // 本地 BBinder 指针
        __u32 handle;               // 远程 Binder 的句柄
    };
    binder_uintptr_t cookie;       // 指向 BBinder 的指针（类型为 BINDER_TYPE_BINDER 时）
};
```

内核驱动在拷贝过程中负责本地对象与远程句柄之间的转换：当进程 A 发送一个包含本地 `BBinder` 指针的 `flat_binder_object` 时，驱动将其转换为进程 B 句柄表中的一个句柄。当进程 B 将该句柄发回时，驱动再将其转换回原始的 `BBinder` 指针。

这种转换对用户空间是透明的 —— `Parcel` 的 `writeStrongBinder()` 和 `readStrongBinder()` 方法处理序列化，内核则处理句柄到指针的转换。

### 9.7.14 Parcel 的对象数组

`Parcel` 的“对象数组”记录了数据缓冲区中所有内嵌 `flat_binder_object` 结构体的字节偏移量。当内核驱动将 `Parcel` 从一个进程拷贝到另一个进程时，它会：

1.  拷贝原始数据缓冲区
2.  遍历对象数组
3.  对每个偏移量，读取该位置的 `flat_binder_object`
4.  转换 Binder 引用（本地指针 <-> 远程句柄）
5.  将文件描述符复制到目标进程

这就是 `Parcel::ipcObjectsCount()` 和 `Parcel::ipcObjects()` 存在的原因：

```c++
size_t ipcObjectsCount() const { return mObjectsSize / sizeof(binder_size_t); }
const binder_size_t* ipcObjects() const { return mObjects; }
```

### 9.7.15 事务标志

多个标志控制事务行为：

| 标志 | 值 | 含义 |
|------|------|---------|
| `TF_ONE_WAY` | 0x01 | 异步（单向发出后即忘） |
| `TF_ROOT_OBJECT` | 0x04 | 内容为 Binder RPC 的根对象 |
| `TF_STATUS_CODE` | 0x08 | 数据是一个状态码（错误回复） |
| `TF_ACCEPT_FDS` | 0x10 | 允许事务中包含文件描述符 |
| `TF_CLEAR_BUF` | 0x20 | 使用后清除事务缓冲区（用于敏感数据） |
| `TF_UPDATE_TXN` | 0x40 | 更新一个现有的待处理异步事务 |

`TF_ACCEPT_FDS` 标志总是由 `IPCThreadState::transact()` 设置：

```c++
status_t IPCThreadState::transact(int32_t handle,
                                  uint32_t code, const Parcel& data,
                                  Parcel* reply, uint32_t flags)
{
    // ...
    flags |= TF_ACCEPT_FDS;
    // ...
}
```

`TF_CLEAR_BUF` 标志用于包含敏感数据（如密码或加密密钥）的事务 —— 它告诉内核在事务完成后将缓冲区清零。
## 9.8 高级主题

### 9.8.1 Binder 观察者（BinderObserver）

`BinderObserver` 基础设施（通过 `BINDER_WITH_OBSERVERS` 启用）为 binder 事务提供遥测数据：

```cpp
// frameworks/native/libs/binder/include/binder/ProcessState.h
#if defined(LIBBINDER_BINDER_OBSERVER) && defined(BINDER_WITH_KERNEL_IPC)
#define BINDER_WITH_OBSERVERS
#endif
```

启用后，每个 `IPCThreadState` 都会持有一个统计队列：

```cpp
// frameworks/native/libs/binder/include/binder/IPCThreadState.h
#ifdef BINDER_WITH_OBSERVERS
    std::shared_ptr<BinderStatsSpscQueue> mBinderStatsQueue;
#endif
```

### 9.8.2 调用限制

`ProcessState` 支持调用限制，以便捕获不正确的用法：

```cpp
// frameworks/native/libs/binder/include/binder/ProcessState.h
enum class CallRestriction {
    NONE,                   // all calls okay
    ERROR_IF_NOT_ONEWAY,    // log when calls are blocking
    FATAL_IF_NOT_ONEWAY,    // abort process on blocking calls
};
```

`servicemanager` 使用了 `FATAL_IF_NOT_ONEWAY`，因为它绝不允许发起阻塞式的 binder 调用（以避免死锁——所有进程都需要 servicemanager，因此来自 servicemanager 的阻塞调用可能使系统陷入死锁）。

### 9.8.3 后台调度

当 binder 调用到达时，内核可能会将接收线程移动到后台调度组，以防止优先级反转。该行为可以被禁用：

```cpp
// frameworks/native/libs/binder/IPCThreadState.cpp
void IPCThreadState::disableBackgroundScheduling(bool disable)
{
    gDisableBackgroundScheduling.store(disable, std::memory_order_relaxed);
}
```

`servicemanager` 禁用了后台调度，以使其始终以高优先级运行。

### 9.8.4 调度器策略继承

BBinder 支持继承调用方的调度器策略：

```cpp
// frameworks/native/libs/binder/include/binder/Binder.h
void setMinSchedulerPolicy(int policy, int priority);
bool isInheritRt();
void setInheritRt(bool inheritRt);
```

当 `inheritRt` 为真并且调用方是实时线程时，接收线程会在事务持续期间临时继承实时调度策略。这对音频和显示管线至关重要。

### 9.8.5 扩展

扩展机制允许在不修改原始接口的情况下，向 binder 对象附加额外的接口：

```cpp
// frameworks/native/libs/binder/include/binder/IBinder.h (line ~157)
status_t getExtension(sp<IBinder>* out);
```

使用模式（源自 IBinder.h 文档）：

```cpp
// Server side:
sp<MyFoo> foo = new MyFoo; // AOSP class
sp<MyBar> bar = new MyBar; // custom extension
foo->setExtension(bar);

// Client side:
sp<IBinder> barBinder;
binder->getExtension(&barBinder);
sp<IBar> bar = interface_cast<IBar>(barBinder);
// bar is null if no extension or wrong type
```

这是下游厂商扩展 AOSP 接口而不修改它们的推荐方式。

### 9.8.6 Binder 录制

BBinder 支持将所有事务录制到文件描述符中，以用于调试和回放：

```cpp
// frameworks/native/libs/binder/include/binder/BpBinder.h
status_t startRecordingBinder(const binder::unique_fd& fd);
status_t stopRecordingBinder();
```

该功能仅限 root 访问，并且必须在构建时通过 `BINDER_ENABLE_RECORDING` 显式启用。录制的事务可通过 `RecordedTransaction` 类进行回放，用于测试和调试。

### 9.8.7 Binder 接口稳定性等级

稳定性系统可防止不稳定接口意外跨边界使用：

```mermaid
graph TD
    V["VINTF Stability<br/>Cross-partition safe"] --> S["System Stability<br/>Within system partition"]
    S --> U["Undeclared Stability<br/>Within compilation unit"]

    style V fill:#e8f5e9
    style S fill:#fff3e0
    style U fill:#ffebee
```

当 binder 对象跨越分区边界（例如从 system 分区到 vendor 分区）时，会检查其稳定性等级。VINTF 稳定的接口可以跨越任何边界。系统稳定的接口只能在系统分区内使用。未声明接口（默认情况）只能在其编译单元内使用。

这一规则由 `Stability` 类在运行时强制执行——在创建每个 binder 对象时，该类会为其盖上对应的稳定性等级。

### 9.8.8 Binder 线程池配置模式

不同的服务使用不同的线程池配置：

| 服务 | 最大线程数 | 模式 |
|---------|------------|---------|
| servicemanager | 0 | 采用 Looper 的单线程事件循环 |
| system_server | 31 | 为大量并发客户端提供的大型线程池 |
| SurfaceFlinger | 4 | 为显示客户端提供的中等线程池 |
| 典型 HAL | 0 | 单个主线程 + 按需生成 |
| 媒体服务 | 可变 | 取决于并发流的数量 |

线程数是内核管理的最大数量。总的线程数为：
```
total = startThreadPool(1) + setThreadPoolMaxThreadCount(N) + joinThreadPool(M)
      = 1 + N + M
```

其中：

- `startThreadPool()` 总是产生 1 个线程
- 内核可以按需再生成最多 N 个额外线程
- M 个额外线程通过直接调用 `joinThreadPool()` 加入

---
## 9.9 远程过程调用粘合机制（RPC Binder）

传统 Binder 依赖 `/dev/binder` 内核驱动，要求通信双方进程共享同一个 Linux 内核。RPC Binder（在 Android 12 中引入）用**基于套接字（socket）的传输**替代了内核驱动，使 Binder 通信能够跨越内核边界——可用于虚拟机之间、网络连接中外或可信执行环境中。

### 9.9.1 为什么需要 RPC Binder？

内核 binder 驱动有一个根本限制：客户端与服务端必须运行在同一个内核上，且都能访问同一个 `/dev/binder` 设备。这在以下几种场景下无法满足：

| 场景 | 问题 | RPC Binder 解决方案 |
|---|---|---|
| 受保护虚拟机（pKVM） | 客户机 VM 无权访问宿主机的 `/dev/binder` | vsock 传输 |
| Microdroid | 运行隔离工作负载的轻量级 VM | Unix 域套接字（Unix domain socket）引导 |
| Trusty TEE（可信执行环境） | 安全世界使用独立内核 | TIPC 传输 |
| 远程调试 | 开发者机器 ≠ 设备内核 | TCP/inet 传输 |
| CompOS（编译操作系统） | 在隔离 VM 中编译 | 通过 vsock 访问宿主机服务 |

### 9.9.2 架构

RPC Binder 复刻了内核 binder 的 BBinder/BpBinder 模型，但将驱动替换为基于套接字的用户空间线缆协议（wire protocol）：

```mermaid
sequenceDiagram
    participant App as 应用
    participant RpcSession as RpcSession
    participant Socket as Socket
    participant RpcServer as RpcServer
    participant Service as 服务

    App->>RpcSession: 调用代理对象
    RpcSession->>Socket: 序列化事务并发送
    Socket->>RpcServer: 数据包
    RpcServer->>Service: 分派到 BnFoo
    Service->>RpcServer: 返回结果
    RpcServer->>Socket: 回复包
    Socket->>RpcSession: 数据包
    RpcSession->>App: 返回结果
```

核心要义在于，**AIDL 接口在 RPC Binder 上无需修改即可使用**。一个用 `BnFoo`（继承自 `BBinder`）实现的服务可以通过 `RpcServer` 暴露，而无需对服务本身做任何代码更改。客户端通过 `RpcSession` 获取 `BpBinder` 代理，并像使用内核 binder 代理一样调用它。

### 9.9.3 核心类

#### RpcServer

`RpcServer` 监听接入连接并将其分派到处理线程上。它支持多种传输搭建方法：

```cpp
// 通过 vsock 监听
RpcServer::make(RpcServer::Options(), RpcTransportCtxFactory::vsock());

// 通过 Unix 域套接字监听
RpcServer::make(RpcServer::Options(), RpcTransportCtxFactory::unixDomain());

// 通过引导套接字监听（接受已有连接套接字）
RpcServer::make(RpcServer::Options(), RpcTransportCtxFactory::unixDomainBootstrap());
```

`setPerSessionRootObject()` 工厂函数会为每个客户端会话创建一个全新的根 binder 对象——适用于服务端需要维护每个客户端的状态或隔离的场景。

#### RpcSession

`RpcSession` 建立通往 `RpcServer` 的出站连接，并提供客户端侧的 binder 代理：

```cpp
auto session = RpcSession::make();
session->setDedicatedTransport(RpcTransportCtxFactory::vsock());
session->connectVsock(hostCid, port);
auto binder = session->getRootObject<IFoo>();
binder->doSomething();
```

#### RpcState

`RpcState` 实现了线缆协议状态机——将事务序列化为 `RpcWireTransaction` 结构，管理跨套接字的 binder 引用计数，并处理异步（单向）事务的顺序。

### 9.9.4 线缆协议

RPC 线缆协议在 `RpcWireFormat.h` 中定义，由长度前缀的消息组成：

#### 连接握手

```mermaid
sequenceDiagram
    participant Client as 客户端
    participant Server as 服务端

    Client->>Server: RPC_CONNECTION_OPTION_ACK<br/>会话 ID（Session ID）
    Server->>Client: RPC_CONNECTION_INIT<br/>服务器版本、会话 ID 确认
    Client->>Server: RPC_CONNECTION_SETUP_COMPLETE<br/>客户端版本
    Note over Client,Server: 现在可开始进行 binder 事务
```

```cpp
struct RpcConnectionHeader {
    uint32_t version;       // 协议版本
    uint32_t options;       // RPC_CONNECTION_OPTION_*
    uint8_t  sessionId[32]; // 用于多路复用的随机会话 ID
};
```

会话 ID 为 32 字节（`kSessionIdBytes`），由服务端在创建新会话时随机生成。

#### 事务格式

线缆上每条消息都以 `RpcWireHeader` 开头：

```cpp
struct RpcWireHeader {
    uint32_t command;       // RPC_COMMAND_*
    uint32_t bodySize;      // 消息体大小
    uint32_t flags;         // 标志位
    uint32_t asyncNumber;   // 单向事务的序号
    uint32_t binderId;      // 目标 binder 引用 ID
};
```

`asyncNumber` 字段可确保单向事务按序递交，因为套接字传输在多连接下并不保证有序递交。

#### 协议版本

| 版本 | 特性 |
|---|---|
| 0 | 初始协议 |
| 1 | 回复中显式声明 parcel 大小 |
| 2 | 事务头部中包含 binder 位置（当前稳定版） |
| 3 | 下一版本（开发中） |
| 0xF0000000 | 实验版本（仅供开发） |

版本协商在连接握手阶段进行——客户端发送其支持的最高版本，服务端以自身支持且 ≤ 客户端最高版本的版本来响应。

### 9.9.5 传输层

#### Unix 域套接字（Unix Domain Sockets）

这是设备内 RPC Binder 最常用的传输方式。在内核 binder 不可用或不合适时，用于同一设备上不同进程之间的通信：

```cpp
// 通过文件系统路径连接
auto session = RpcSession::make();
session->setDedicatedTransport(RpcTransportCtxFactory::unixDomain());
session->connectUnixDomain("/dev/socket/rpc_service");
```

引导模式（bootstrap）传入一对已连接的套接字，适用于父子进程通信：

```cpp
// 由父进程传入一对已连接的套接字 fd
auto server = RpcServer::make(
    RpcServer::Options(),
    RpcTransportCtxFactory::unixDomainBootstrap()
);
server->iUnderstandThisCodeIsExperimentalAndIWillNotUseItInProduction();
server->setupUnixDomainBootstrap(fd[0]);
```

#### Vsock（虚拟机套接字）

Vsock 提供 VM 客户机与宿主机之间的直接通信，无需网络配置。这是**pKVM 受保护虚拟机**和 **Microdroid** 的主要传输方式：

```cpp
// 客户端：连接到宿主机的 vsock CID 和端口
session->setDedicatedTransport(RpcTransportCtxFactory::vsock());
session->connectVsock(VMADDR_CID_HOST, vsockPort);
```

```cpp
// 服务端：在宿主机上监听 vsock 端口
auto server = RpcServer::make(
    RpcServer::Options(),
    RpcTransportCtxFactory::vsock()
);
server->iUnderstandThisCodeIsExperimentalAndIWillNotUseItInProduction();
server->setupVsockServer(vsockPort);
```

#### TCP/IP（Inet）

用于可通过网络访问的 RPC 服务，主要用于测试和远程调试场景：

```cpp
auto server = RpcServer::make(
    RpcServer::Options(),
    RpcTransportCtxFactory::tcp()
);
server->setupInetServer(port, /*allowAnon*/ true);
```

#### Trusty TIPC

用于与 Trusty 可信执行环境（TEE）通信的专用传输。使用 Trusty 的进程间通信机制（IPC）而非套接字：

```cpp
auto server = RpcServer::make(
    RpcServer::Options(),
    RpcTransportCtxFactory::trusty()
);
server->setupTrusty(trustyIpcHandle);
```

Trusty 传输允许 Android 服务通过与其常规 binder 调用相同的 AIDL 接口定义，调用安全世界中的服务（如 Keymaster 或 Gatekeeper）。

### 9.9.6 安全：TLS 与身份认证

对于跨越信任边界的传输，RPC Binder 支持 TLS 加密：

```cpp
auto session = RpcSession::make();
auto auth = RpcAuth::make();
auth->setCertificate(RpcCertificateFormat::PEM, certPemData);
auth->setPrivateKey(RpcKeyFormat::PEM, keyPemData);
session->setAuth(std::move(auth));
```

TLS 实现基于 OpenSSL，并支持：

- **`RpcAuth`** — 使用证书和私钥配置 SSL 上下文
- **`RpcCertificateVerifier`** — 自定义的对等证书验证回调
- **证书格式** — PEM 和 DER（`RpcCertificateFormat.h`）
- **密钥格式** — PEM 和 DER（`RpcKeyFormat.h`）

对于同一设备内部的传输（Unix 域套接字），通常无需 TLS——直接使用原始（未加密）传输：

```cpp
auto session = RpcSession::make();
session->setDedicatedTransport(RpcTransportCtxFactory::unixDomain());
// 默认无身份认证，适用于本地传输
```

### 9.9.7 文件描述符传递

RPC Binder 可以使用套接字辅助数据（`SCM_RIGHTS`）跨进程传递文件描述符，类似于内核 binder 的 `flat_binder_object`：

```cpp
// 启用文件描述符传递
session->setFileDescriptorTransportMode(
    RpcSockopt::FileDescriptorTransportMode::UNIX
);
```

这对于跨 RPC 边界共享内存映射缓冲区、硬件设备句柄或其他内核资源至关重要。

### 9.9.8 线程模型

RPC Binder 对每个会话管理两个连接池：

```mermaid
graph TD
    subgraph 每个会话的连接池
        Outgoing[出站连接<br/>客户端→服务端请求]
        Incoming[入站连接<br/>服务端→客户端回调]
    end
    ServerThreads[服务端线程<br/>RpcServer::setMaxThreads]
    ClientThreads[客户端线程<br/>RpcSession 线程池]

    Outgoing --> ClientThreads
    Incoming --> ServerThreads
```

- **出站连接**承载客户端到服务端的事务。连接池大小由 `setMaxOutgoingConnections()` 限制（默认为 10）。
- **入站连接**处理服务端到客户端的回调（反向调用）。由 `setMaxIncomingThreads()` 限制。
- **服务端线程**通过 `RpcServer::setMaxThreads()` 管理。

对于嵌入式环境（Trusty），可通过 `BINDER_RPC_SINGLE_THREADED` 编译标志启用**单线程模式**，该模式用空操作实现替代互斥体和线程。

### 9.9.9 Rust 和 NDK 绑定

#### Rust API

`rpcbinder` crate 为 RPC Binder 提供了 Rust 绑定：

```rust
use rpcbinder::{RpcServer, RpcSession};

let server = RpcServer::new_vsock(port)?;
server.set_per_session_root_object(|_session| {
    // 每次连接时创建一个新的服务实例
    Rc::new(MyService::new())
});
```

Rust API 支持：

- `RpcServer::new_vsock()` — vsock 服务器
- `RpcServer::new_unix_domain_bootstrap()` — 引导服务器
- `RpcSession` — 客户端连接
- `FileDescriptorTransportMode` — 文件描述符传递配置

#### NDK API（不稳定版）

NDK 提供了用于 RPC Binder 的 C API，目前标记为不稳定（仅平台可用）：

```c
#include <android/binder_rpc.h>

ABinderRpc_Server* server = ABinderRpc_newServer();
ABinderRpc_setupVsockServer(server, port);
ABinderRpc_server_start(server);
```

### 9.9.10 AOSP 中的使用案例

#### Microdroid 和受保护虚拟机

RPC Binder 的主要产品级使用场景是 **Microdroid**——一个用于隔离计算的轻量级 Android VM。虚拟机管理器（`virtmgr`）通过 vsock 使用 RPC Binder 向客户机 VM 暴露服务：

```mermaid
graph LR
    subgraph Host[宿主机 Android]
        virtmgr[virtmgr 守护进程]
        RpcServer[RpcServer (vsock)]
        servicemanager[servicemanager]
    end
    subgraph Guest[客户机 VM (Microdroid)]
        Client[客户端应用]
        RpcSession[RpcSession (vsock)]
    end

    Client -->|AIDL 调用| RpcSession
    RpcSession -->|Vsock| RpcServer
    RpcServer --> virtmgr
    virtmgr --> servicemanager
```

客户机 VM 中没有 `/dev/binder` 设备。所有与宿主机的 binder 通信都通过 vsock 上的 RPC Binder 进行。`virtmgr` 守护进程创建一个 `RpcServer`，接受来自客户机的 vsock 连接，并为一组经过筛选的宿主机服务提供访问能力。

```cpp
// virtmgr: 设置 RPC 服务器
auto server = RpcServer::make(
    RpcServer::Options().setNumThreads(2),
    RpcTransportCtxFactory::vsock()
);
server->iUnderstandThisCodeIsExperimentalAndIWillNotUseItInProduction();
server->setupVsockServer(kVsockPort);
server->setPerSessionRootObject([](wp<RpcSession> session) {
    return sp<MicrodroidService>::make(session);
});
```

NDK 示例（`vm_demo_native`）展示了客户机 VM 中的客户端侧：

```c
// 客户机 VM 端
ABinderRpc_Session* session = ABinderRpc_newSession();
ABinderRpc_setupVsock(session, VMADDR_CID_HOST, port);
AIBinder* binder = ABinderRpc_getRootObject(session);
AIBinder_call(binder, method, ...);
```

#### CompOS（编译操作系统）

CompOS 在一个隔离的 VM 中运行 `dex2oat`（DEX 到本机代码编译），以保障验证启动的完整性。它使用 RPC Binder 接收来自宿主机的编译请求并返回编译产物。

#### Trusty TEE 通信

基于 TIPC 的 RPC Binder 为 Trusty 安全世界服务提供标准 AIDL 接口。服务（如 Keymaster 和 Gatekeeper）无需使用自定义 IPC 协议，而是可以在 Android 和 Trusty 两侧使用相同的 AIDL 定义：

```mermaid
graph TD
    subgraph Android[Android 世界]
        Client[客户端]
        AIDL_Android[AIDL 接口定义]
    end
    subgraph Trusty[Trusty 安全世界]
        Service[服务实现]
        AIDL_Trusty[AIDL 接口定义]
    end
    RPC[RPC Binder over TIPC]

    Client --> AIDL_Android
    AIDL_Android --> RPC
    RPC --> AIDL_Trusty
    AIDL_Trusty --> Service
```

#### 通过 Accessor API 在 VM 中访问服务

在 VM 中运行 binder 客户端最困难的部分并非传输，而是**服务发现**：基于 `defaultServiceManager()` 编写的代码期望通过名称查找服务并获取 binder，但客户机 VM 中没有内核 `servicemanager`，也不存在 `/dev/binder`。Android 17 通过 RPC **Accessor（访问器）** API 弥合了这一差距，该 API 允许进程注册一个回调，按需生成指向真实服务的连接。随后，现有的 `IServiceManager` 风格查找会透明地通过 RPC Binder 进行路由。

该机制分为两层。`libbinder` 中的 C++ 层注册了一个提供器，将实例名称映射到 `Accessor` binder：

```cpp
// frameworks/native/libs/binder/RpcAccessor.cpp
void addRpcAccessor(const std::string& instance,
                    const sp<IAccessor>& accessor);
```

NDK 层（`libbinder_ndk`）将同一机制以稳定的 C API 公开。进程一次性注入一个提供器回调；服务管理器垫片在首次请求注册实例时调用该回调：

```c
// frameworks/native/libs/binder/ndk/accessor.cpp
void ABinderRpc_addAccessorProvider(
    ABinderRpc_AccessorProvider provider,
    void* context
);
```

一个 `ABinderRpc_Accessor` 本身由一个连接信息回调构建，该回调返回实例的套接字坐标（vsock CID/端口、Unix 路径等）：

```c
ABinderRpc_Accessor* ABinderRpc_Accessor_new(
    ABinderRpc_Accessor_getConnectionInfo getInfo,
    void* context
);
```

相应的 C++ 自由函数 `delegateAccessor()`
（`frameworks/native/libs/binder/include/binder/IServiceManager.h:347`）将从一个进程获取的 Accessor 包装后，使其可在本地重新提供。在 Android 17 周期中，这些 API 已提升至 LLNDK，以便核心平台之外的平台组件（如 `virtmgr`）能够使用它们。

服务管理器从另一端进行配合。如 9.5.5 节所示，当请求的实例在 VINTF 中声明了 Accessor 时，`tryGetService()` 会返回一个 `os::Service::Tag::accessor` 类型的 binder，而不是直接返回服务本身。新的 `IServiceManager::checkServiceAccess` AIDL 方法
（`frameworks/native/cmds/servicemanager/ServiceManager.cpp:1213`）允许一个受信任的代理（如 `virtmgr`）代表某个 VM 客户端，将针对某个名称的 SELinux `find`/`add`/`list` 检查委托给 `servicemanager`，这样即使传输是基于套接字的，策略决策仍然会在真实的调用方上下文中进行。

### 9.9.11 内核 Binder 与 RPC Binder

| 方面 | 内核 Binder | RPC Binder |
|---|---|---|
| **传输方式** | `/dev/binder` 驱动 | 套接字（Unix/vsock/TCP/TIPC） |
| **数据拷贝** | 通过 `mmap` 实现一次拷贝 | 标准套接字 send/recv |
| **作用范围** | 仅限同一内核 | 跨内核、跨机器 |
| **文件描述符传递** | `flat_binder_object` | `SCM_RIGHTS` 辅助数据 |
| **线程管理** | 内核管理的线程池 | 用户空间线程池 |
| **引用计数** | 内核追踪 | 线缆协议（`DEC_STRONG`） |
| **死亡通知** | 内核讣告机制 | 连接关闭检测 |
| **性能** | 延迟更低（mmap） | 延迟较高（套接字拷贝） |
| **安全性** | 使用来自内核的 UID/PID | TLS 证书 / 套接字权限 |
| **AIDL 兼容性** | 原生 | 完全兼容（相同的接口） |

---
## 9.10 调试与诊断

### 9.10.1 debugfs 接口

binder 驱动通过 debugfs 暴露调试信息：

```bash
# 可用的 debugfs 文件
/sys/kernel/debug/binder/
├── failed_transaction_log  # 记录失败的事务
├── transaction_log         # 最近事务的循环日志
├── transactions            # 正在进行的事务
├── stats                   # 全局统计信息
├── state                   # binder 状态摘要
└── proc/
    └── <pid>/              # 每个进程的状态
        ├── state
        └── transaction_log
```

**示例：查看所有 binder 进程：**
```bash
ls /sys/kernel/debug/binder/proc/
```

**示例：查看特定进程的事务：**
```bash
cat /sys/kernel/debug/binder/proc/1234/transaction_log
```

### 9.10.2 Perfetto 跟踪

`servicemanager` 与 Perfetto 集成以进行跟踪：

```cpp
// frameworks/native/cmds/servicemanager/main.cpp
ATRACE_BEGIN("ServiceManager::addService");
// ...
ATRACE_CALL(handleAddService);
// ...
ATRACE_END();
```

每个 `addService`、`getService` 和 `checkService` 调用都会被跟踪。

### 9.10.3 service 命令

`service` shell 命令直接与服务交互：

```bash
# 列出所有已注册的服务
service list

# 检查特定服务
service check SurfaceFlinger

# 获取服务的引用（需要 su）
service call activity 1599295570  # 调用 ActivityManager 方法
```

### 9.10.4 常见错误码

| 错误 | 含义 |
|-------|---------|
| `DEAD_OBJECT` | 服务端进程已终止 |
| `FAILED_TRANSACTION` | 事务失败（缓冲区溢出、进程冻结等） |
| `PERMISSION_DENIED` | SELinux 拒绝了访问 |
| `BAD_TYPE` | 接口描述符不匹配 |
| `UNKNOWN_TRANSACTION` | 服务端无法识别事务码 |
| `FDS_NOT_ALLOWED` | 此事务中不允许使用文件描述符 |

### 9.10.5 诊断 Binder 缓冲区耗尽

当进程的 binder 缓冲区填满时，您会看到类似以下的错误：

```
Binder: 1234:1234 transaction failed 29201/-28, size 76-0 line 3034
// -28 = ENOSPC (No space left on device)
```

要诊断：

```bash
# 检查进程的 binder 缓冲区使用情况
cat /sys/kernel/debug/binder/proc/<pid>/state

# 检查失败的事务日志
cat /sys/kernel/debug/binder/failed_transaction_log

# 检查调用统计信息（需要 root）
watch -n 1 'cat /sys/kernel/debug/binder/stats | grep "free async\|free buffer\|proc"'
```

常见原因：

1. **onTransact 处理程序较慢：** 服务端处理事务耗时过长，导致缓冲区被排队的请求填满
2. **Binder 线程饥饿：** 所有线程都处于繁忙状态，新事务进入队列
3. **大型事务：** 通过 Binder 发送位图或大型数据，而不是使用共享内存

### 9.10.6 使用 atrace 跟踪 Binder 事务

```bash
# 跟踪所有 binder 事务
atrace -t 10 binder

# 跟踪 binder 事务和调度
atrace -t 10 binder_driver sched
```

### 9.10.7 监控 Binder 代理计数

```bash
# 检查当前 binder 代理计数（dumpsys）
dumpsys binder_proxy_stats

# 监控代理计数是否超过阈值
logcat | grep "Binder.* proxy limit"
```

代理节流水位（低水位 2000 / 警告水位 2250 / 高水位 2500）可以通过调试版本上的系统属性进行配置。

### 9.10.8 使用 binder_exception_to_string

在调试 AIDL binder 异常时，可以解码状态码：

| 异常码 | 名称 | 含义 |
|----------------|------|---------|
| -1 | `EX_SECURITY` | 安全违规 |
| -2 | `EX_BAD_PARCELABLE` | 错误的 parcelable 数据 |
| -3 | `EX_ILLEGAL_ARGUMENT` | 无效参数 |
| -4 | `EX_NULL_POINTER` | 空指针 |
| -5 | `EX_ILLEGAL_STATE` | 无效状态 |
| -6 | `EX_NETWORK_MAIN_THREAD` | 主线程上进行网络操作 |
| -7 | `EX_UNSUPPORTED_OPERATION` | 不支持的操作 |
| -8 | `EX_SERVICE_SPECIFIC` | 服务特定错误（带有详细代码） |
| -9 | `EX_PARCELABLE` | 自定义 parcelable 异常 |
| -128 | `EX_TRANSACTION_FAILED` | 事务失败 |

这些是 AIDL `binder::Status` 的异常码，不同于内核级别的 `status_t` 返回码。

### 9.10.9 通用 Netlink Binder 报告

9.10.1 节中的 debugfs 文件是一种*拉取*接口：用户空间必须去读取它们。
Android 17 添加了一个*推送*诊断通道，以便用户空间可以在 binder 驱动端错误发生时订阅它们，该功能实现在
`frameworks/native/libs/binder/BinderNetlink.cpp` 中。它使用 Linux 通用 netlink 而不是 debugfs。

`BinderNetlink::open()` 解析内核中名为 `"binder"` 的通用 netlink 族（`genl_ctrl_resolve`），并加入其多播组 `"report"`（`genl_ctrl_resolve_grp`）。然后内核会针对值得关注的事件多播报告，`getReport()` / `readReport()` 将 netlink 属性解码为 `Report` 结构体。属性集
（`frameworks/native/libs/binder/BinderNetlink.cpp:43`）携带错误代码和事务的上下文：

| 属性 | 含义 |
|-----------|---------|
| `BINDER_A_REPORT_ERROR` | 事件的驱动端错误代码 |
| `BINDER_A_REPORT_CONTEXT` | 哪个 binder 上下文（binder / hwbinder / vndbinder） |
| `BINDER_A_REPORT_FROM_PID` / `..._FROM_TID` | 发送方进程和线程 |
| `BINDER_A_REPORT_TO_PID` / `..._TO_TID` | 目标进程和线程 |
| `BINDER_A_REPORT_IS_REPLY` | 失败的事务是否为回复 |
| `BINDER_A_REPORT_FLAGS` / `..._CODE` / `..._DATA_SIZE` | 事务标志、代码和大小 |

由于每个报告都指定了双方端点以及 binder 上下文，守护进程可以构建系统范围的画面，了解*谁*正在遇到 `FAILED_TRANSACTION`、缓冲区满或目标冻结错误，而无需逐进程抓取 debugfs。
`getStatistics()` 公开了已接收和已丢弃报告的计数器。该功能依赖于匹配的内核 uapi 头文件
（`<linux/android/binder_netlink.h>`）；当缺少该头文件时，文件会编入属性定义的供应商副本，因此构建仍能在较旧内核上工作。
## 9.11 Android 17 更新

Binder（Binder）已较为成熟，因此 Android 17 的改动是增量式的，而非结构性的：内核驱动程序、`libbinder` ABI 以及 AIDL 工具链在形态上均无变化。本轮工作的重点集中在三个方面：可诊断性（更丰富的错误码和基于推送的报告通道）、减少冻结器（freezer）交互中的丢失情况，以及扩展 RPC Binder，使 Binder 客户端能够在完全没有内核 Binder 的环境中运行。前面的章节已将以上内容融入相应的代码路径中；本节将其集中汇总，以便于查看 Android 17 的变更概览。

### 9.11.1 针对冻结目标的专用错误码

向处于冻结器 control group（freezer cgroup）中的进程发送同步事务始终会失败，但 `libbinder` 此前将失败报为通用的 `FAILED_TRANSACTION`，与缓冲区满或调用格式错误的错误无法区分。Android 17 新增了一个专用的 `FROZEN_OBJECT` 状态（`system/core/libutils/include/utils/Errors.h:72`，定义为 `UNKNOWN_ERROR + 9`）。当构建标志 `android.os.binder.flags.enable_frozen_object_error`（`frameworks/native/libs/binder/flags.aconfig`）被设置时，`waitForResponse()` 会将内核的 `BR_FROZEN_REPLY` 映射为 `FROZEN_OBJECT` 而非 `FAILED_TRANSACTION`（`frameworks/native/libs/binder/IPCThreadState.cpp:1196`，由第 105 行的辅助函数 `enableFrozenObjectErrorCode()` 进行门控）。该标志为 `is_fixed_read_only`，因此是编译时常量，未使用的分支会被死代码消除。带来的好处是，调用方现在能够区分“被调用方暂时冻结，待其解冻后重试”与真正的错误。这与第 9.2.9 节的冻结通知机制相配合：已注册 `FrozenStateChangeCallback` 的客户端在目标解冻时会收到通知，并可重新发起调用。

### 9.11.2 通用 Netlink Binder 报告

第 9.10.9 节描述了新增的 `BinderNetlink.cpp` 诊断通道：通过通用 Netlink（generic-netlink）订阅内核 Binder 驱动的 `"binder"` 族和 `"report"` 多播组，在错误发生时即把结构化的错误报告（`BINDER_A_REPORT_ERROR`、`BINDER_A_REPORT_CONTEXT`、发送者和接收者的 PID 与 TID、标志、代码、大小）推送到用户空间。这是首个无需轮询 debugfs 的 Binder 诊断接口，并且由于每个报告都指名了通信双方以及 Binder 上下文，守护进程便可全系统范围内归属故障来源。

### 9.11.3 Binder 观察器：延迟直方图和垃圾调用检测

第 9.8.1 节引入的可选 `BinderObserver` 基础设施在本轮周期中获得了更丰富的统计流水线，相关代码位于 `frameworks/native/libs/binder/observer/` 下。`IPCThreadState::executeCommand()` 现在会为每个所服务的事务加上 `BinderObserver::onBeginTransaction()` / `onEndTransaction()` 括号记录（`frameworks/native/libs/binder/IPCThreadState.cpp:1752`），记录调用 UID、接口和方法。`HistogramScale`（`frameworks/native/libs/binder/observer/HistogramScale.h`）以指数比例（系数 1.2）对事务延迟进行分桶，而 `BinderStatsPusher`（`frameworks/native/libs/binder/observer/BinderStatsPusher.h`）则聚合收集到的 `BinderCallData`，并作为原子推送到 `statsd`，其中包括 Binder 垃圾调用信号。每个线程的统计队列采用惰性分配，因此未选择加入的进程无需付出任何开销。`frameworks/native/libs/binder/flags.aconfig` 中的两个只读标志控制着新行为：`binder_stats_v3`（延迟直方图、主线程检测、进程状态检测）以及第 9.11.1 节中的 `enable_frozen_object_error`。

### 9.11.4 缓存的进程身份标识

此前，当没有活跃的事务身份时，`getCallingUid()` 和 `clearCallingIdentity()` 会回退到 `getuid()` / `getpid()` 系统调用。性能剖析表明，这在 `system_server` 中耗费了可观的指令周期（它位于 `clearCallingIdentity()` 的热路径上）。Android 17 在首次使用时即将进程的 UID 和 PID 记忆在 `IPCThreadState` 中（`frameworks/native/libs/binder/IPCThreadState.cpp:463`，`getCallingUid()` 返回 `mCallingUid.value()` 或缓存的 `getuid()`），从而避免重复的系统调用。这在现有的规则下是安全的——进程在 `fork()` 之后不得使用 Binder（9.3.4 节），因此缓存的标识永远不会过期。

### 9.11.5 RPC Binder 访问器接入 LLNDK

最大的 RPC Binder 变更是第 9.9.10 节和第 9.5.5 节详述的 **Accessor（访问器）** 发现机制。进程注册一个 `RpcAccessorProvider`（`frameworks/native/libs/binder/include/binder/IServiceManager.h:275`）——或通过 NDK 注册一个 `ABinderRpc_AccessorProvider`（`frameworks/native/libs/binder/ndk/include_platform/android/binder_rpc.h:147`）——该提供者将服务实例名称映射到访问器 Binder。当某个实例被声明为基于访问器时，普通的 `IServiceManager` 查找便会透明地通过 RPC Binder 进行路由：服务管理器返回一个 `os::Service::Tag::accessor` Binder（9.5.5 节），而新增的 `IServiceManager::checkServiceAccess` AIDL 方法（`frameworks/native/cmds/servicemanager/ServiceManager.cpp:1213`）允许类似 `virtmgr` 这样的可信代理以真实调用者的上下文委托进行 SELinux 检查。这些 NDK API 在 Android 17 开发周期中被提升到了 LLNDK，使得核心平台之外的平台组件也可以使用它们，这便让位于受保护虚拟机（VM）内的客户端能够按名称调用宿主机服务，而无需接触 `/dev/binder`。

### 9.11.6 专用计算核心（Private Compute Core）事务审计

对于专用计算核心 / 专用计算服务（Private Compute Core / Private Compute Services）进程，Android 17 在 `libbinder` 中增加了可选择加入的传出事务审计功能。当框架标志 `android.app.privatecompute.flags.enablePccFrameworkSupport` 开启时，属于 PCC/PCS UID 的 `ProcessState::isOutgoingTransactionsAuditable()` 被设为 true，`IPCThreadState::logPccTransaction()`（`frameworks/native/libs/binder/IPCThreadState.cpp:1698`）会记录每个非 PCC 到 PCC 的传出调用的接口和方法名，存入一个 `PersistableBundle`，并将其转发到 `pcc_sandbox_native` 服务的审计日志中。该查找受速率限制，因此即便审计服务缺失也不会造成日志泛滥。这使得 PCC 沙箱具有权威记录，可了解沙箱内组件通过 Binder 访问了哪些框架接口。
## 9.12 动手实践：编写一个 Binder 服务

本节将逐步指导你创建一个完整的 Binder 服务与客户端。我们将创建一个简单的“echo”服务来展示完整的生命周期。

### 9.12.1 步骤1：定义 AIDL 接口

创建 AIDL 文件：

```aidl
// hardware/interfaces/example/echo/aidl/android/hardware/echo/IEchoService.aidl
package android.hardware.echo;

interface IEchoService {
    /** Echo back the input string */
    String echo(in String input);

    /** Return the number of echo calls made */
    int getCallCount();

    /** Fire-and-forget notification */
    oneway void ping();
}
```

### 9.12.2 步骤2：构建配置

为 AIDL 接口创建 `Android.bp`：

```
// hardware/interfaces/example/echo/aidl/Android.bp
aidl_interface {
    name: "android.hardware.echo",
    vendor_available: true,
    srcs: ["android/hardware/echo/*.aidl"],
    stability: "vintf",
    backend: {
        cpp: {
            enabled: true,
        },
        java: {
            enabled: true,
        },
        rust: {
            enabled: true,
        },
    },
}
```

### 9.12.3 步骤3：实现服务（C++）

```cpp
// hardware/interfaces/example/echo/aidl/default/EchoService.h
#pragma once

#include <aidl/android/hardware/echo/BnEchoService.h>
#include <atomic>

namespace aidl::android::hardware::echo {

class EchoService : public BnEchoService {
public:
    // Synchronous: echo back the input
    ndk::ScopedAStatus echo(const std::string& input,
                            std::string* _aidl_return) override {
        mCallCount++;
        *_aidl_return = "Echo: " + input;
        return ndk::ScopedAStatus::ok();
    }

    // Synchronous: return call count
    ndk::ScopedAStatus getCallCount(int32_t* _aidl_return) override {
        *_aidl_return = mCallCount.load();
        return ndk::ScopedAStatus::ok();
    }

    // Oneway: no reply needed
    ndk::ScopedAStatus ping() override {
        ALOGI("Ping received! Call count: %d", mCallCount.load());
        return ndk::ScopedAStatus::ok();
    }

private:
    std::atomic<int32_t> mCallCount{0};
};

}  // namespace aidl::android::hardware::echo
```

### 9.12.4 步骤4：服务主入口点

```cpp
// hardware/interfaces/example/echo/aidl/default/main.cpp
#include "EchoService.h"

#include <android-base/logging.h>
#include <android/binder_manager.h>
#include <android/binder_process.h>

using aidl::android::hardware::echo::EchoService;

int main() {
    // Initialize the binder thread pool
    ABinderProcess_setThreadPoolMaxThreadCount(0);

    // Create the service
    std::shared_ptr<EchoService> echo =
        ndk::SharedRefBase::make<EchoService>();

    // Register with servicemanager
    const std::string instance =
        std::string() + EchoService::descriptor + "/default";
    binder_status_t status = AServiceManager_addService(
        echo->asBinder().get(), instance.c_str());
    CHECK_EQ(status, STATUS_OK)
        << "Failed to register " << instance;

    LOG(INFO) << "EchoService registered as " << instance;

    // Join the thread pool (blocks forever)
    ABinderProcess_startThreadPool();
    ABinderProcess_joinThreadPool();

    // Should not reach here
    LOG(FATAL) << "EchoService exited unexpectedly";
    return EXIT_FAILURE;
}
```

### 9.12.5 步骤5：服务的构建配置

```
// hardware/interfaces/example/echo/aidl/default/Android.bp
cc_binary {
    name: "android.hardware.echo-service",
    relative_install_path: "hw",
    vendor: true,
    srcs: ["main.cpp"],
    shared_libs: [
        "libbase",
        "libbinder_ndk",
        "android.hardware.echo-V1-ndk",
    ],
}
```

### 9.12.6 步骤6：Init 配置

```rc
// hardware/interfaces/example/echo/aidl/default/echo-service.rc
service vendor.echo /vendor/bin/hw/android.hardware.echo-service
    class hal
    user system
    group system
```

### 9.12.7 步骤7：VINTF 清单条目

添加到设备清单中：

```xml
<hal format="aidl">
    <name>android.hardware.echo</name>
    <version>1</version>
    <fqname>IEchoService/default</fqname>
</hal>
```

### 9.12.8 步骤8：编写客户端

```cpp
// A simple client that calls the echo service
#include <aidl/android/hardware/echo/IEchoService.h>
#include <android/binder_manager.h>
#include <android-base/logging.h>

using aidl::android::hardware::echo::IEchoService;

int main() {
    // Get the service
    const std::string instance =
        std::string() + IEchoService::descriptor + "/default";
    std::shared_ptr<IEchoService> service =
        IEchoService::fromBinder(
            ndk::SpAIBinder(AServiceManager_waitForService(
                instance.c_str())));
    CHECK(service != nullptr) << "Failed to get " << instance;

    // Make an echo call
    std::string result;
    auto status = service->echo("Hello, Binder!", &result);
    CHECK(status.isOk()) << "echo failed: "
                         << status.getDescription();
    LOG(INFO) << "Echo result: " << result;

    // Get call count
    int32_t count;
    status = service->getCallCount(&count);
    CHECK(status.isOk());
    LOG(INFO) << "Call count: " << count;

    // Send a oneway ping (returns immediately)
    status = service->ping();
    CHECK(status.isOk());
    LOG(INFO) << "Ping sent (oneway)";

    return 0;
}
```

### 9.12.9 步骤9：用 Rust 实现

同样服务的 Rust 版本：

```rust
// Rust service implementation
use binder::BinderFeatures;
use android_hardware_echo::aidl::android::hardware::echo::IEchoService::{
    BnEchoService, IEchoService,
};
use std::sync::atomic::{AtomicI32, Ordering};

struct EchoService {
    call_count: AtomicI32,
}

impl binder::Interface for EchoService {}

impl IEchoService for EchoService {
    fn echo(&self, input: &str) -> binder::Result<String> {
        self.call_count.fetch_add(1, Ordering::Relaxed);
        Ok(format!("Echo: {}", input))
    }

    fn getCallCount(&self) -> binder::Result<i32> {
        Ok(self.call_count.load(Ordering::Relaxed))
    }

    fn ping(&self) -> binder::Result<()> {
        log::info!("Ping received! Count: {}",
                   self.call_count.load(Ordering::Relaxed));
        Ok(())
    }
}

fn main() {
    binder::ProcessState::start_thread_pool();

    let service = EchoService {
        call_count: AtomicI32::new(0),
    };
    let service_binder = BnEchoService::new_binder(
        service,
        BinderFeatures::default(),
    );

    binder::add_service(
        &format!("{}/default", <BnEchoService as IEchoService>::get_descriptor()),
        service_binder.as_binder(),
    ).expect("Failed to register service");

    binder::ProcessState::join_thread_pool();
}
```

### 9.12.10 步骤10：用 Java 实现客户端

```java
// Java client for the echo service
import android.hardware.echo.IEchoService;
import android.os.IBinder;
import android.os.ServiceManager;
import android.util.Log;

public class EchoClient {
    private static final String TAG = "EchoClient";
    private static final String SERVICE_NAME =
        "android.hardware.echo.IEchoService/default";

    public static void main(String[] args) {
        // Get the service from service manager
        IBinder binder = ServiceManager.waitForService(SERVICE_NAME);
        if (binder == null) {
            Log.e(TAG, "Failed to get echo service");
            return;
        }

        // Convert to typed interface
        IEchoService service = IEchoService.Stub.asInterface(binder);
        if (service == null) {
            Log.e(TAG, "Failed to cast to IEchoService");
            return;
        }

        try {
            // Make a synchronous echo call
            String result = service.echo("Hello from Java!");
            Log.i(TAG, "Echo result: " + result);

            // Get the call count
            int count = service.getCallCount();
            Log.i(TAG, "Call count: " + count);

            // Send a oneway ping
            service.ping();
            Log.i(TAG, "Ping sent");

        } catch (android.os.RemoteException e) {
            Log.e(TAG, "Remote exception: " + e.getMessage());
        }
    }
}
```

在内部，`IEchoService.Stub.asInterface(binder)` 会检查 binder 是本地对象（同一进程）还是远程代理：

- 如果是本地对象，它会直接返回实际的 `IEchoService` 实现（零拷贝，无 IPC）
- 如果是远程对象，它会将其包装在 `IEchoService.Stub.Proxy` 中，通过 Binder 编组调用

这就是通过 `queryLocalInterface()` 优化，避免进程内调用不必要的序列化。

### 9.12.11 步骤11：处理死亡通知

```cpp
// C++ example: Register for death notifications
class MyDeathRecipient : public android::IBinder::DeathRecipient {
public:
    void binderDied(const android::wp<android::IBinder>& who) override {
        ALOGE("Echo service died! Attempting to reconnect...");
        // Reconnect logic here
    }
};

// In client code:
sp<MyDeathRecipient> deathRecipient = sp<MyDeathRecipient>::make();
status_t status = binder->linkToDeath(deathRecipient);
if (status != OK) {
    ALOGE("Failed to link to death: %d", status);
}
```

死亡通知对于健壮的客户端实现至关重要。当服务进程崩溃时，客户端会收到通知，并可以尝试重新连接或清理资源。

### 9.12.12 步骤12：调试你的服务

**列出所有已注册的服务：**

```bash
adb shell service list
# or
adb shell dumpsys -l
```

**检查你的服务是否已注册：**

```bash
adb shell service check android.hardware.echo.IEchoService/default
```

**从命令行调用服务方法：**

```bash
adb shell service call android.hardware.echo.IEchoService/default \
    1 s16 "Hello"
# 1 = FIRST_CALL_TRANSACTION (echo method)
# s16 = String16 argument
```

**转储服务状态：**

```bash
adb shell dumpsys android.hardware.echo.IEchoService/default
```

**查看 Binder 调试信息：**

```bash
adb shell cat /sys/kernel/debug/binder/stats
adb shell cat /sys/kernel/debug/binder/transactions
adb shell cat /sys/kernel/debug/binder/state
```

**使用 systrace/perfetto 查看 Binder 调用：**

```bash
adb shell perfetto -o /data/misc/perfetto-traces/trace \
    -c - <<EOF
buffers: {
    size_kb: 63488
}
data_sources: {
    config {
        name: "linux.ftrace"
        ftrace_config {
            ftrace_events: "binder/*"
        }
    }
}
duration_ms: 5000
EOF
```

### 9.12.13 常见陷阱

1. **Binder 线程池未启动。** 如果忘记调用 `ABinderProcess_startThreadPool()`，你的服务虽然会注册但永远不会响应事务。

2. **在 oneway 方法中阻塞。** oneway 方法应快速返回。耗时的工作应投递到单独的工作线程。

3. **Binder 缓冲区溢出。** 这个 1 MB 的 mmap 缓冲区是所有待处理传入事务共享的。通过 Binder 发送大型数据（例如大位图）是一种反模式——应使用 `ashmem` 或 `ParcelFileDescriptor` 替代。

4. **Binder 代理泄漏。** 过多 `BpBinder` 引用累积而不释放会触发代理节流（阈值为 2500）。这通常表现为 `JavaBinder: !!! FAILED BINDER TRANSACTION !!!`。

5. **缺少 VINTF 声明。** 没有 VINTF 清单条目的 HAL 服务将注册失败，并返回 `EX_ILLEGAL_ARGUMENT`。

6. **错误的 Binder 域。** 供应商进程默认使用 `/dev/vndbinder`。如果你不小心在错误的域上注册，其他域的客户端将无法找到你的服务。

7. **在使用 Binder 之后 fork。** `ProcessState` 会安装 fork 处理器，使子进程中的 binder 文件描述符（FD）失效。在 `fork()` 之后使用 Binder 将导致崩溃：
   ```cpp
   static void verifyNotForked(bool forked) {
       LOG_ALWAYS_FATAL_IF(forked,
           "libbinder ProcessState can not be used after fork");
   }
   ```

### 9.12.14 完整 Binder 服务的架构

```mermaid
graph TD
    subgraph "Service Process"
        direction TB
        M["main()"] --> PS["ProcessState::initWithDriver()"]
        PS --> TB["Open /dev/binder<br/>mmap 1MB buffer"]
        M --> SVC["Create EchoService<br/>(extends BnEchoService)"]
        SVC --> REG["addService('echo', binder)"]
        REG --> SM_CALL["Transact to handle 0<br/>(servicemanager)"]
        M --> TP["startThreadPool()"]
        TP --> JT["joinThreadPool()"]
        JT --> LOOP["Loop: getAndExecuteCommand()"]
        LOOP --> TW["talkWithDriver()<br/>ioctl(BINDER_WRITE_READ)"]
        TW --> EX["executeCommand(BR_TRANSACTION)"]
        EX --> OT["BnEchoService::onTransact()"]
        OT --> EC["EchoService::echo()"]
        EC --> REP["sendReply()"]
        REP --> LOOP
    end

    subgraph "Client Process"
        direction TB
        CM["main()"] --> DSM["defaultServiceManager()"]
        DSM --> WS["waitForService('echo')"]
        WS --> IC["interface_cast<IEchoService>()"]
        IC --> BP["BpEchoService::echo()"]
        BP --> TR["remote()->transact()"]
        TR --> IPT["IPCThreadState::transact()"]
        IPT --> WTD["writeTransactionData()<br/>BC_TRANSACTION"]
        WTD --> WFR["waitForResponse()"]
        WFR --> RES["Read BR_REPLY<br/>Return result"]
    end
```

---
## 9.13 总结

### 关键源文件

| 组件 | 路径 |
|-----------|------|
| ProcessState | `frameworks/native/libs/binder/ProcessState.cpp` |
| IPCThreadState | `frameworks/native/libs/binder/IPCThreadState.cpp` |
| IBinder 头文件 | `frameworks/native/libs/binder/include/binder/IBinder.h` |
| BBinder | `frameworks/native/libs/binder/Binder.cpp` |
| BpBinder | `frameworks/native/libs/binder/BpBinder.cpp` |
| IInterface | `frameworks/native/libs/binder/include/binder/IInterface.h` |
| Parcel | `frameworks/native/libs/binder/include/binder/Parcel.h` |
| IServiceManager | `frameworks/native/libs/binder/include/binder/IServiceManager.h` |
| servicemanager 入口 | `frameworks/native/cmds/servicemanager/main.cpp` |
| ServiceManager | `frameworks/native/cmds/servicemanager/ServiceManager.cpp` |
| 访问控制 | `frameworks/native/cmds/servicemanager/Access.cpp` |
| servicemanager.rc | `frameworks/native/cmds/servicemanager/servicemanager.rc` |
| vndservicemanager.rc | `frameworks/native/cmds/servicemanager/vndservicemanager.rc` |
| AIDL 编译器 | `system/tools/aidl/aidl.cpp` |
| AIDL 到 C++ | `system/tools/aidl/aidl_to_cpp.cpp` |
| AIDL 到 Java | `system/tools/aidl/aidl_to_java.cpp` |
| AIDL 到 Rust | `system/tools/aidl/aidl_to_rust.cpp` |
| Rust binder | `frameworks/native/libs/binder/rust/src/lib.rs` |
| Rust binder 特质 | `frameworks/native/libs/binder/rust/src/binder.rs` |
| Rust 代理 | `frameworks/native/libs/binder/rust/src/proxy.rs` |
| Rust 原生 | `frameworks/native/libs/binder/rust/src/native.rs` |
| hwservicemanager | `system/hwservicemanager/ServiceManager.h` |
| hwservicemanager.rc | `system/hwservicemanager/hwservicemanager.rc` |
| LazyServiceRegistrar | `frameworks/native/libs/binder/include/binder/LazyServiceRegistrar.h` |
| 内核头文件桥接 | `frameworks/native/libs/binder/binder_module.h` |
| libbinder 功能标志 | `frameworks/native/libs/binder/flags.aconfig` |
| Netlink 报告 (17) | `frameworks/native/libs/binder/BinderNetlink.cpp` |
| Binder 观察器 (17) | `frameworks/native/libs/binder/observer/BinderObserver.cpp` |
| Binder 统计推送器 (17) | `frameworks/native/libs/binder/observer/BinderStatsPusher.h` |
| RPC 访问器（NDK） | `frameworks/native/libs/binder/ndk/include_platform/android/binder_rpc.h` |
| Rust RPC 访问器 | `frameworks/native/libs/binder/rust/src/accessor.rs` |
| 错误码 | `system/core/libutils/include/utils/Errors.h` |

### 架构总结

```mermaid
graph TB
    subgraph "Application Layer"
        APP["App (Java/Kotlin)"]
        SYS["system_server"]
    end

    subgraph "AIDL / HIDL Layer"
        AIDL["AIDL Compiler"]
        JAVA_STUB["Java Stubs"]
        CPP_STUB["C++ Stubs"]
        RUST_STUB["Rust Stubs"]
    end

    subgraph "libbinder Layer"
        BB["BBinder"]
        BP["BpBinder"]
        IPC["IPCThreadState"]
        PS["ProcessState"]
    end

    subgraph "Kernel Layer"
        BD["/dev/binder"]
        HBD["/dev/hwbinder"]
        VBD["/dev/vndbinder"]
    end

    subgraph "Service Managers"
        SM["servicemanager"]
        HSM["hwservicemanager"]
        VSM["vndservicemanager"]
    end

    APP --> JAVA_STUB
    SYS --> CPP_STUB
    AIDL --> JAVA_STUB
    AIDL --> CPP_STUB
    AIDL --> RUST_STUB

    JAVA_STUB --> BP
    CPP_STUB --> BB
    CPP_STUB --> BP
    RUST_STUB --> BP

    BB --> IPC
    BP --> IPC
    IPC --> PS
    PS --> BD
    PS --> HBD
    PS --> VBD

    BD --> SM
    HBD --> HSM
    VBD --> VSM
```

### 关键要点

1. **Binder（Binder）是一个单拷贝的进程间通信（IPC）机制**，通过内存映射实现高性能。内核将数据直接拷贝到接收者的映射缓冲区中。

2. **每次事务都携带有内核验证的身份信息**（用户标识符 UID、进程标识符 PID、安全增强型 Linux SELinux 上下文），使其成为 Android 安全模型的基石。

3. **带有引用计数和死亡通知的对象引用语义**，支持健壮的分布式对象生命周期管理。

4. **架构是分层的：** 内核驱动 -> libbinder（C++/Rust） -> AIDL（Android 接口定义语言）生成的桩代码 -> 服务实现。

5. **servicemanager 是整个系统的名称服务器**，受到 SELinux 和 VINTF 清单验证的保护。

6. **三个 Binder 域**（binder、hwbinder、vndbinder）强制实施了框架与供应商之间的 Treble（Project Treble）架构边界。

7. **对于所有新的 Binder 接口，AIDL 是标准的接口定义语言**，可为 Java、C++、NDK C++ 和 Rust 生成代码。

8. **从 Android 13 开始，硬件接口定义语言 HIDL（HIDL）和硬件 Binder（hwbinder）已被弃用**，转向 AIDL 用于硬件抽象层（HAL）接口。

9. **Android 17 对 Binder 的边缘进行了打磨而非重塑：** 为冻结目标提供了明确的 `FROZEN_OBJECT` 错误码，为驱动端错误报告提供了通用 netlink 推送信道，在 Binder 观察器中加入了延迟直方图统计，在热路径 `clearCallingIdentity()` 上缓存了进程身份，并将远程过程调用 Binder 访问器（RPC Binder Accessors）提升到长期支持的本地开发套件（LLNDK），使得 Binder 客户端即使在没有内核 Binder 的虚拟机（VM）中也能运行。

---

*下一章：第 10 章将在本章所介绍的 AIDL 和 Binder 概念基础上，探讨硬件抽象层（HAL）架构。*