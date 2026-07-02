# 第 6 章：系统属性

Android 的系统属性（system properties）是一个设备级的键值存储，为进程间传递配置数据提供了主要机制。从早期启动期间 init 设置 `ro.build.fingerprint` 的那一刻，到 Java 应用程序读取 `persist.sys.language` 以确定用户语言环境的瞬间，系统属性渗透在 Android 技术栈的每一层。它们具有体积小（历史上键最长 32 字节，可变属性值最长 92 字节）、速度快（读取无需 IPC——仅通过共享内存查找）和受控（写入由 init 通过 Unix 域套接字进行中介，并由 SELinux 强制执行）的特点。

尽管看似简单，系统属性却包含了共享内存区域、字典树（trie）数据结构、SELinux 强制访问控制、protobuf 序列化的持久存储以及构建时类型系统等元素之间的复杂交互。本章通过阅读实际的 AOSP 源代码，从 `bionic/libc/system_properties/` 中的 bionic 实现，到 `system/core/init/property_service.cpp` 中的属性服务，再到 `frameworks/base/core/java/android/os/SystemProperties.java` 中的 Java API，以及 Soong 构建系统的 `sysprop_library` 模块类型，逐层剖析每个部分。
## 6.1 属性架构

### 6.1.1 设计目标与约束

系统属性（system property）机制的设计受几个严格约束的限制，这些约束塑造了其架构：

1. **无锁读取。** 任何进程必须能够读取任何属性，而无需获取锁或执行进程间通信（IPC）。这至关重要，因为属性读取发生在热路径中——每次 `getprop` 调用、每次 Java 对构建特征的反射、每个原生（native）守护进程检查调试标志时都会触发。

2. **单一写入者。** 只有 init 进程（PID 1）可以修改包含属性数据的共享内存区域。所有其他进程必须通过 Unix 域套接字向 init 发送请求。

3. **SELinux 强制执行。** 读取和写入均受 SELinux 控制。属性命名空间被划分为 SELinux 上下文，进程必须具备适当的 `property_service { set }` 或 `file { read }` 权限。

4. **引导时不可变性。** 以 `ro.`（只读）为前缀的属性在引导期间仅能被设置一次，之后在设备的整个生命周期内变得不可变。

5. **持久性。** 以 `persist.` 为前缀的属性通过写入 `/data/property/persistent_properties` 文件（以 protobuf 序列化格式）在重启后存活。

```mermaid
graph TB
    subgraph "User Space Processes"
        APP["Application<br/>(Java/Kotlin)"]
        NATIVE["Native Daemon<br/>(C/C++)"]
        SHELL["Shell<br/>(getprop/setprop)"]
    end

    subgraph "Property Read Path (Lock-free)"
        SHM["Shared Memory<br/>/dev/__properties__/*"]
    end

    subgraph "Property Write Path (IPC)"
        SOCK["Unix Domain Socket<br/>/dev/socket/property_service"]
        INIT["init (PID 1)<br/>PropertyService Thread"]
    end

    subgraph "Storage"
        BUILDPROP["/system/build.prop<br/>/vendor/build.prop<br/>/product/etc/build.prop"]
        PERSIST["/data/property/<br/>persistent_properties"]
        KERNEL["Kernel cmdline<br/>androidboot.*"]
    end

    APP -->|"__system_property_find<br/>(mmap read)"| SHM
    NATIVE -->|"__system_property_find<br/>(mmap read)"| SHM
    SHELL -->|"__system_property_find<br/>(mmap read)"| SHM

    APP -->|"__system_property_set<br/>(socket write)"| SOCK
    NATIVE -->|"__system_property_set<br/>(socket write)"| SOCK
    SHELL -->|"__system_property_set<br/>(socket write)"| SOCK

    SOCK --> INIT
    INIT -->|"__system_property_update<br/>__system_property_add"| SHM
    INIT -->|"WritePersistentProperty"| PERSIST

    BUILDPROP -->|"PropertyLoadBootDefaults"| INIT
    KERNEL -->|"ProcessKernelCmdline"| INIT
    PERSIST -->|"LoadPersistentProperties"| INIT

    style SHM fill:#00b894,color:#fff
    style INIT fill:#0984e3,color:#fff
    style SOCK fill:#6c5ce7,color:#fff
    style PERSIST fill:#e17055,color:#fff
```

### 6.1.2 共享内存区域

系统属性机制的基础是一组位于 `/dev/__properties__/` 下的内存映射文件。此目录驻留在 `tmpfs` 文件系统上，意味着它完全存在于 RAM 中。Init 在引导早期创建此目录：

```
// Source: system/core/init/property_service.cpp, PropertyInit()
void PropertyInit() {
    selinux_callback cb;
    cb.func_audit = PropertyAuditCallback;
    selinux_set_callback(SELINUX_CB_AUDIT, cb);

    mkdir("/dev/__properties__", S_IRWXU | S_IXGRP | S_IXOTH);
    CreateSerializedPropertyInfo();
    if (__system_property_area_init()) {
        LOG(FATAL) << "Failed to initialize property area";
    }
    if (!property_info_area.LoadDefaultPath()) {
        LOG(FATAL) << "Failed to load serialized property info file";
    }
    ...
}
```

函数 `__system_property_area_init()` 在 bionic 中实现，并创建实际的内存映射文件。每个 SELinux 上下文在 `/dev/__properties__/` 下均获得其自身的文件，此外还有一个用于全局序列号的特殊文件。

每个属性区域的大小定义于 `bionic/libc/system_properties/prop_area.cpp` 中：

```c
// Source: bionic/libc/system_properties/prop_area.cpp
#ifdef LARGE_SYSTEM_PROPERTY_NODE
constexpr size_t PA_SIZE = 1024 * 1024;       // 1 MB
#else
constexpr size_t PA_SIZE = 128 * 1024;        // 128 KB
#endif
constexpr uint32_t PROP_AREA_MAGIC = 0x504f5250;  // "PROP" in little-endian
constexpr uint32_t PROP_AREA_VERSION = 0xfc6ed0ab;
```

每个属性区域文件使用带 `MAP_SHARED` 标志的 `mmap()` 创建，以便 init（写入者）和所有其他进程（读取者）看到相同的物理页：

```c
// Source: bionic/libc/system_properties/prop_area.cpp
prop_area* prop_area::map_prop_area_rw(const char* filename, const char* context,
                                       bool* fsetxattr_failed) {
    const int fd = open(filename, O_RDWR | O_CREAT | O_NOFOLLOW | O_CLOEXEC | O_EXCL, 0444);
    ...
    if (context) {
        if (fsetxattr(fd, XATTR_NAME_SELINUX, context, strlen(context) + 1, 0) != 0) {
            // SELinux context labeling for the property file
            ...
        }
    }

    if (ftruncate(fd, PA_SIZE) < 0) { ... }

    void* const memory_area = mmap(nullptr, pa_size_, PROT_READ | PROT_WRITE,
                                   MAP_SHARED, fd, 0);
    ...
    prop_area* pa = new (memory_area) prop_area(PROP_AREA_MAGIC, PROP_AREA_VERSION);
    close(fd);
    return pa;
}
```

注意，init 以 `O_RDWR` 打开文件并将其映射为 `PROT_READ | PROT_WRITE`，而所有其他进程以只读方式打开同一文件并将其映射为 `PROT_READ`：

```c
// Source: bionic/libc/system_properties/prop_area.cpp
prop_area* prop_area::map_prop_area(const char* filename) {
    int fd = open(filename, O_CLOEXEC | O_NOFOLLOW | O_RDONLY);
    ...
    prop_area* map_result = map_fd_ro(fd);
    ...
}
```

`map_fd_ro` 函数还验证所有权和权限：

```c
prop_area* prop_area::map_fd_ro(const int fd) {
    struct stat fd_stat;
    if (fstat(fd, &fd_stat) < 0) { return nullptr; }

    if ((fd_stat.st_uid != 0) || (fd_stat.st_gid != 0) ||
        ((fd_stat.st_mode & (S_IWGRP | S_IWOTH)) != 0) ||
        (fd_stat.st_size < static_cast<off_t>(sizeof(prop_area)))) {
        return nullptr;  // Refuse to map files not owned by root
    }
    ...
    void* const map_result = mmap(nullptr, pa_size_, PROT_READ, MAP_SHARED, fd, 0);
    ...
}
```

此安全检查确保只有 root 所有、非组/全局可写的文件才会被接受为有效的属性区域。

### 6.1.3 prop_area 结构

`prop_area` 结构充当每个内存映射属性文件的头部。它定义于 `bionic/libc/system_properties/include/system_properties/prop_area.h` 中：

```c
// Source: bionic/libc/system_properties/include/system_properties/prop_area.h
class prop_area {
 public:
    prop_area(const uint32_t magic, const uint32_t version)
        : magic_(magic), version_(version) {
        atomic_store_explicit(&serial_, 0u, memory_order_relaxed);
        memset(reserved_, 0, sizeof(reserved_));
        bytes_used_ = sizeof(prop_trie_node);
        // Reserve space for the "dirty backup area" right after the root node.
        // This area is PROP_VALUE_MAX bytes and is used for wait-free reads.
        bytes_used_ += __builtin_align_up(PROP_VALUE_MAX, sizeof(uint_least32_t));
    }

 private:
    uint32_t bytes_used_;
    atomic_uint_least32_t serial_;
    uint32_t magic_;
    uint32_t version_;
    uint32_t reserved_[28];
    char data_[0];           // Flexible array member: the actual trie data
};
```

内存布局如下：

```
+---------------------+  offset 0
|   bytes_used_ (4B)  |
+---------------------+  offset 4
|   serial_ (4B)      |  Atomic, incremented on every property change
+---------------------+  offset 8
|   magic_ (4B)       |  0x504f5250 ("PROP")
+---------------------+  offset 12
|   version_ (4B)     |  0xfc6ed0ab
+---------------------+  offset 16
|   reserved_[28]     |  112 bytes of reserved space
+---------------------+  offset 128
|   data_[]           |  <-- Trie nodes, prop_info entries, values
|   ...               |
+---------------------+  offset PA_SIZE (128KB or 1MB)
```

`serial_` 字段至关重要。每次该区域内的任何属性被添加或修改时，它都会原子递增。读取者可通过轮询 `__system_property_area_serial()` 返回的序列号来检测变化，而无需任何锁定。

`data_[]` 区域以根 `prop_trie_node` 开头，后跟一个 `PROP_VALUE_MAX` 大小的“脏备份区域”，然后是所有动态分配的 trie 节点和属性信息条目。

### 6.1.4 Trie 结构

属性存储在混合 trie（前缀树）/二叉树结构中。属性名称的每个由 `.` 分隔的段成为 trie 中的一个节点。在每一级，兄弟节点按二叉搜索树组织以实现高效查找。

源代码中的规范注释精美地说明了这一点：

```
// Source: bionic/libc/system_properties/include/system_properties/prop_area.h
//
// Properties are stored in a hybrid trie/binary tree structure.
// Each property's name is delimited at '.' characters, and the tokens are put
// into a trie structure.  Siblings at each level of the trie are stored in a
// binary tree.  For instance, "ro.secure"="1" could be stored as follows:
//
// +-----+   children    +----+   children    +--------+
// |     |-------------->| ro |-------------->| secure |
// +-----+               +----+               +--------+
//                       /    \                /   |
//                 left /      \ right   left /    |  prop   +===========+
//                     v        v            v     +-------->| ro.secure |
//                  +-----+   +-----+     +-----+            +-----------+
//                  | net |   | sys |     | com |            |     1     |
//                  +-----+   +-----+     +-----+            +===========+
```

`prop_trie_node` 结构：

```c
// Source: bionic/libc/system_properties/include/system_properties/prop_area.h
struct prop_trie_node {
    uint32_t namelen;

    // Atomic "pointers" (actually offsets from data_ base)
    // Using release-consume ordering for thread safety
    atomic_uint_least32_t prop;       // -> prop_info if property exists here
    atomic_uint_least32_t left;       // -> left child in BST
    atomic_uint_least32_t right;      // -> right child in BST
    atomic_uint_least32_t children;   // -> first child in trie (next level)

    char name[0];                     // Flexible: the segment name

    prop_trie_node(const char* name, const uint32_t name_length) {
        this->namelen = name_length;
        memcpy(this->name, name, name_length);
        this->name[name_length] = '\0';
    }
};
```

```mermaid
graph TD
    ROOT["Root Node<br/>(empty)"]

    RO["ro<br/>prop_trie_node"]
    SYS["sys<br/>prop_trie_node"]
    PERSIST["persist<br/>prop_trie_node"]
    NET["net<br/>prop_trie_node"]
    DEBUG["debug<br/>prop_trie_node"]

    RO_BUILD["build<br/>prop_trie_node"]
    RO_PRODUCT["product<br/>prop_trie_node"]
    RO_HARDWARE["hardware<br/>prop_trie_node"]
    RO_BOOT["boot<br/>prop_trie_node"]
    RO_SECURE["secure<br/>prop_trie_node"]

    RO_BUILD_FP["fingerprint<br/>prop_trie_node"]
    RO_BUILD_TYPE["type<br/>prop_trie_node"]

    PI_SECURE["prop_info<br/>ro.secure = 1"]
    PI_FP["prop_info<br/>ro.build.fingerprint =<br/>google/raven/..."]
    PI_TYPE["prop_info<br/>ro.build.type = userdebug"]

    ROOT -->|children| RO
    RO -->|right BST| SYS
    SYS -->|right BST| PERSIST
    RO -->|left BST| NET
    NET -->|left BST| DEBUG

    RO -->|children| RO_BUILD
    RO_BUILD -->|right BST| RO_PRODUCT
    RO_PRODUCT -->|right BST| RO_HARDWARE
    RO_BUILD -->|left BST| RO_BOOT
    RO_HARDWARE -->|right BST| RO_SECURE

    RO_BUILD -->|children| RO_BUILD_FP
    RO_BUILD_FP -->|right BST| RO_BUILD_TYPE

    RO_SECURE -->|prop| PI_SECURE
    RO_BUILD_FP -->|prop| PI_FP
    RO_BUILD_TYPE -->|prop| PI_TYPE

    style ROOT fill:#2d3436,color:#fff
    style PI_SECURE fill:#00b894,color:#fff
    style PI_FP fill:#00b894,color:#fff
    style PI_TYPE fill:#00b894,color:#fff
```

`find_property` 方法遍历此 trie 来定位属性：

```c
// Source: bionic/libc/system_properties/prop_area.cpp
const prop_info* prop_area::find_property(prop_trie_node* const trie,
    const char* name, uint32_t namelen,
    const char* value, uint32_t valuelen, bool alloc_if_needed) {
    if (!trie) return nullptr;

    const char* remaining_name = name;
    prop_trie_node* current = trie;
    while (true) {
        const char* sep = strchr(remaining_name, '.');
        const bool want_subtree = (sep != nullptr);
        const uint32_t substr_size = (want_subtree)
            ? sep - remaining_name : strlen(remaining_name);

        if (!substr_size) return nullptr;

        // Navigate to children, creating if needed
        prop_trie_node* root = nullptr;
        uint_least32_t children_offset =
            atomic_load_explicit(&current->children, memory_order_relaxed);
        if (children_offset != 0) {
            root = to_prop_trie_node(&current->children);
        } else if (alloc_if_needed) {
            uint_least32_t new_offset;
            root = new_prop_trie_node(remaining_name, substr_size, &new_offset);
            if (root) {
                atomic_store_explicit(&current->children, new_offset,
                                      memory_order_release);
            }
        }
        if (!root) return nullptr;

        // Binary search among siblings
        current = find_prop_trie_node(root, remaining_name, substr_size,
                                       alloc_if_needed);
        if (!current) return nullptr;
        if (!want_subtree) break;
        remaining_name = sep + 1;
    }

    // Check if this node has a prop_info attached
    uint_least32_t prop_offset =
        atomic_load_explicit(&current->prop, memory_order_relaxed);
    if (prop_offset != 0) {
        return to_prop_info(&current->prop);
    } else if (alloc_if_needed) {
        // Allocate new prop_info
        ...
    }
    return nullptr;
}
```

对于诸如 `ro.build.fingerprint` 的属性名称，查找过程如下：

1. 从根节点开始，下降到子节点
2. 在子节点中二叉搜索 `ro` 段
3. 下降到 `ro` 的子节点，二叉搜索 `build`
4. 下降到 `build` 的子节点，二叉搜索 `fingerprint`
5. 返回附加到 `fingerprint` 节点的 `prop_info`

兄弟节点中的二叉搜索在 `find_prop_trie_node` 中实现：

```c
// Source: bionic/libc/system_properties/prop_area.cpp
prop_trie_node* prop_area::find_prop_trie_node(prop_trie_node* const trie,
    const char* name, uint32_t namelen, bool alloc_if_needed) {
    prop_trie_node* current = trie;
    while (true) {
        if (!current) return nullptr;
        const int ret = cmp_prop_name(name, namelen, current->name,
                                       current->namelen);
        if (ret == 0) return current;        // Found
        if (ret < 0) {                       // Go left
            uint_least32_t left_offset =
                atomic_load_explicit(&current->left, memory_order_relaxed);
            if (left_offset != 0) {
                current = to_prop_trie_node(&current->left);
            } else {
                if (!alloc_if_needed) return nullptr;
                // Allocate new node to the left
                ...
            }
        } else {                             // Go right
            ...
        }
    }
}
```

### 6.1.5 prop_info 结构

每个实际的属性值存储在 `prop_info` 结构中，定义于 `bionic/libc/system_properties/include/system_properties/prop_info.h`：

```c
// Source: bionic/libc/system_properties/include/system_properties/prop_info.h
struct prop_info {
    static constexpr uint32_t kLongFlag = 1 << 16;
    static constexpr size_t kLongLegacyErrorBufferSize = 56;

    atomic_uint_least32_t serial;
    union {
        char value[PROP_VALUE_MAX];       // 92 bytes for short values
        struct {
            char error_message[kLongLegacyErrorBufferSize];
            uint32_t offset;              // Offset to long value
        } long_property;
    };
    char name[0];                         // Property name follows

    bool is_long() const {
        return (load_const_atomic(&serial, memory_order_relaxed) & kLongFlag) != 0;
    }

    const char* long_value() const {
        return reinterpret_cast<const char*>(this) + long_property.offset;
    }
};

static_assert(sizeof(prop_info) == 96, "sizeof struct prop_info must be 96 bytes");
```

`prop_info` 中的 `serial` 字段有多重用途：

- **位 0（脏位）：** 当写入正在进行时置 1。遇到脏序列号的读取者改为从备份区域读取。
- **位 16（长标志）：** 如果值超过 `PROP_VALUE_MAX`（92 字节）则置 1。只读属性可利用此机制存储任意长的值。
- **位 24-31（值长度）：** 高字节编码当前值的长度。
- **其余位：** 单调递增的计数器。

`prop_info` 的内存布局：

```
+----------------------------+  offset 0
|  serial (4B, atomic)       |  Dirty bit | Long flag | Length | Counter
+----------------------------+  offset 4
|  value[92] or              |  For short: inline value
|  { error_msg[56]           |  For long: error message buffer
|    offset (4B) }           |            + offset to long value
+----------------------------+  offset 96
|  name[] (variable)         |  Full property name, null-terminated
+----------------------------+
```

### 6.1.6 无等待读取协议

系统属性机制实现了一套复杂的无等待读取协议，确保即使在写入进行中，读取者也绝不会阻塞。该协议依赖于 `serial` 字段和“脏备份区域”。

当 init 需要更新属性时，它在 `bionic/libc/system_properties/system_properties.cpp` 中遵循以下序列：

```c
// Source: bionic/libc/system_properties/system_properties.cpp
int SystemProperties::Update(prop_info* pi, const char* value, unsigned int len) {
    ...
    uint32_t serial = atomic_load_explicit(&pi->serial, memory_order_relaxed);
    unsigned int old_len = SERIAL_VALUE_LEN(serial);

    // Step 1: Copy old value to dirty backup area
    memcpy(pa->dirty_backup_area(), pi->value, old_len + 1);

    // Step 2: Set dirty bit (bit 0 = 1)
    serial |= 1;
    atomic_store_explicit(&pi->serial, serial, memory_order_release);

    // Step 3: Memory fence before value update
    atomic_thread_fence(memory_order_release);

    // Step 4: Copy new value into prop_info
    memcpy(pi->value, value, len + 1);

    // Step 5: Clear dirty bit, update length and counter
    int new_serial = (len << 24) | ((serial + 1) & 0xffffff);
    atomic_store_explicit(&pi->serial, new_serial, memory_order_release);

    // Step 6: Wake waiters via futex
    __futex_wake(&pi->serial, INT32_MAX);

    // Step 7: Increment the global area serial
    atomic_store_explicit(serial_pa->serial(),
        atomic_load_explicit(serial_pa->serial(), memory_order_relaxed) + 1,
        memory_order_release);
    __futex_wake(serial_pa->serial(), INT32_MAX);
    return 0;
}
```

在读取端，`ReadMutablePropertyValue` 处理脏位：

```c
// Source: bionic/libc/system_properties/system_properties.cpp
uint32_t SystemProperties::ReadMutablePropertyValue(const prop_info* pi, char* value) {
    uint32_t new_serial = load_const_atomic(&pi->serial, memory_order_acquire);
    uint32_t serial;
    unsigned int len;
    for (;;) {
        serial = new_serial;
        len = SERIAL_VALUE_LEN(serial);
        if (__predict_false(SERIAL_DIRTY(serial))) {
            // Writer is mid-update: read from backup area instead
            prop_area* pa = contexts_->GetPropAreaForName(pi->name);
            memcpy(value, pa->dirty_backup_area(), len + 1);
        } else {
            memcpy(value, pi->value, len + 1);
        }
        atomic_thread_fence(memory_order_acquire);
        new_serial = load_const_atomic(&pi->serial, memory_order_relaxed);
        if (__predict_true(serial == new_serial)) {
            break;  // Serial unchanged: read was consistent
        }
        // Serial changed during read: retry
        atomic_thread_fence(memory_order_acquire);
    }
    return serial;
}
```

```mermaid
sequenceDiagram
    participant Writer as init (Writer)
    participant SHM as Shared Memory
    participant Reader as Process (Reader)

    Note over SHM: serial=0x01000002<br/>value="old_val"

    Writer->>SHM: Copy old value to dirty backup area
    Writer->>SHM: Set serial dirty bit (serial |= 1)
    Writer->>SHM: memcpy new value into prop_info

    Reader->>SHM: Load serial (sees dirty bit set)
    Reader->>SHM: Read from dirty backup area ("old_val")
    Reader->>SHM: Re-load serial
    Note over Reader: Serial changed -> retry

    Writer->>SHM: Update serial: new length + cleared dirty bit
    Writer->>SHM: futex_wake()

    Reader->>SHM: Load serial (dirty bit clear)
    Reader->>SHM: Read value from prop_info ("new_val")
    Reader->>SHM: Re-load serial (matches -> success)
    Note over Reader: Read complete: "new_val"
```

只读属性（`ro.*`）获得一项优化：由于它们在设置后绝不会改变，读取者完全跳过脏位协议：

```c
// Source: bionic/libc/system_properties/system_properties.cpp
void SystemProperties::ReadCallback(const prop_info* pi,
    void (*callback)(void* cookie, const char* name,
                     const char* value, uint32_t serial),
    void* cookie) {
    if (is_read_only(pi->name)) {
        // Read-only: no dirty bit check needed
        uint32_t serial = load_const_atomic(&pi->serial, memory_order_relaxed);
        if (pi->is_long()) {
            callback(cookie, pi->name, pi->long_value(), serial);
        } else {
            callback(cookie, pi->name, pi->value, serial);
        }
        return;
    }
    // Mutable property: use the full protocol
    char value_buf[PROP_VALUE_MAX];
    uint32_t serial = ReadMutablePropertyValue(pi, value_buf);
    callback(cookie, pi->name, value_buf, serial);
}
```

### 6.1.7 长属性值

在历史上，属性值被限制为 `PROP_VALUE_MAX`（92 字节）。从 Android O 开始，只读（`ro.*`）属性可以使用“长属性”机制超越此限制。当值超过 `PROP_VALUE_MAX` 时，序列中的 `kLongFlag`（位 16）被设置，并且值被存储在属性区域内的单独偏移位置：

```c
// Source: bionic/libc/system_properties/prop_area.cpp
prop_info* prop_area::new_prop_info(const char* name, uint32_t namelen,
    const char* value, uint32_t valuelen, uint_least32_t* const off) {
    uint_least32_t new_offset;
    void* const p = allocate_obj(sizeof(prop_info) + namelen + 1, &new_offset);
    if (p == nullptr) return nullptr;

    prop_info* info;
    if (valuelen >= PROP_VALUE_MAX) {
        // Long value: allocate separate storage
        uint32_t long_value_offset = 0;
        char* long_location = reinterpret_cast<char*>(
            allocate_obj(valuelen + 1, &long_value_offset));
        if (!long_location) return nullptr;

        memcpy(long_location, value, valuelen);
        long_location[valuelen] = '\0';

        // Store offset relative to the prop_info structure
        long_value_offset -= new_offset;
        info = new (p) prop_info(name, namelen, long_value_offset);
    } else {
        // Short value: store inline
        info = new (p) prop_info(name, namelen, value, valuelen);
    }
    *off = new_offset;
    return info;
}
```

`prop_info` 上的 `long_value()` 方法重建指针：

```c
const char* long_value() const {
    return reinterpret_cast<const char*>(this) + long_property.offset;
}
```

这使得像 `ro.build.fingerprint`（可能相当长）这样的属性能够存储其完整值而不会被截断。

### 6.1.8 property_info Trie（SELinux 上下文 Trie）

与存储实际值的属性值 trie 相独立，存在第二个 trie 结构，它将属性名称映射到其 SELinux 上下文和类型信息。这是“property_info”trie，被序列化到 `/dev/__properties__/property_info` 中。

Init 在启动时从 `property_contexts` 文件构建此 trie：

```c
// Source: system/core/init/property_service.cpp
void CreateSerializedPropertyInfo() {
    auto property_infos = std::vector<PropertyInfoEntry>();

    // Load platform property contexts
    if (access("/system/etc/selinux/plat_property_contexts", R_OK) != -1) {
        LoadPropertyInfoFromFile(
            "/system/etc/selinux/plat_property_contexts", &property_infos);

        // Load partition-specific contexts
        LoadPropertyInfoFromFile(
            "/system_ext/etc/selinux/system_ext_property_contexts", ...);
        LoadPropertyInfoFromFile(
            "/vendor/etc/selinux/vendor_property_contexts", ...);
        LoadPropertyInfoFromFile(
            "/product/etc/selinux/product_property_contexts", ...);
        LoadPropertyInfoFromFile(
            "/odm/etc/selinux/odm_property_contexts", ...);
    }
    ...

    // Serialize into a compact binary format
    auto serialized_contexts = std::string();
    auto error = std::string();
    if (!BuildTrie(property_infos, "u:object_r:default_prop:s0", "string",
                   &serialized_contexts, &error)) {
        LOG(ERROR) << "Unable to serialize property contexts: " << error;
        return;
    }

    // Write to /dev/__properties__/property_info
    WriteStringToFile(serialized_contexts, PROP_TREE_FILE, 0444, 0, 0, false);
    selinux_android_restorecon(PROP_TREE_FILE, 0);
}
```

序列化的 property_info trie 定义于 `system/core/property_service/libpropertyinfoparser/include/property_info_parser/property_info_parser.h` 中：

```c
// Source: system/core/property_service/libpropertyinfoparser/.../property_info_parser.h
struct PropertyInfoAreaHeader {
    uint32_t current_version;
    uint32_t minimum_supported_version;
    uint32_t size;
    uint32_t contexts_offset;     // -> array of SELinux context strings
    uint32_t types_offset;        // -> array of type strings
    uint32_t root_offset;         // -> root TrieNodeInternal
};

struct TrieNodeInternal {
    uint32_t property_entry;      // -> PropertyEntry for this node
    uint32_t num_child_nodes;
    uint32_t child_nodes;         // -> sorted array of child node offsets
    uint32_t num_prefixes;
    uint32_t prefix_entries;      // -> prefix match entries
    uint32_t num_exact_matches;
    uint32_t exact_match_entries; // -> exact match entries
};

struct PropertyEntry {
    uint32_t name_offset;
    uint32_t namelen;
    uint32_t context_index;       // Index into contexts array
    uint32_t type_index;          // Index into types array
};
```

```mermaid
graph TB
    subgraph "property_info file (/dev/__properties__/property_info)"
        HDR["PropertyInfoAreaHeader<br/>version, size<br/>contexts_offset<br/>types_offset<br/>root_offset"]

        CTX_ARRAY["Contexts Array<br/>[0] u:object_r:default_prop:s0<br/>[1] u:object_r:system_prop:s0<br/>[2] u:object_r:radio_prop:s0<br/>[3] u:object_r:debug_prop:s0<br/>..."]

        TYPE_ARRAY["Types Array<br/>[0] string<br/>[1] bool<br/>[2] int<br/>[3] uint<br/>..."]

        ROOT["Root TrieNodeInternal<br/>children: [ro, sys, net, persist, debug, ...]"]

        RO_NODE["'ro' TrieNodeInternal<br/>context_index: 1<br/>prefix_entries: [...]<br/>children: [build, product, ...]"]

        DEBUG_NODE["'debug' TrieNodeInternal<br/>context_index: 3<br/>type_index: 0 (string)"]
    end

    HDR --> CTX_ARRAY
    HDR --> TYPE_ARRAY
    HDR --> ROOT
    ROOT --> RO_NODE
    ROOT --> DEBUG_NODE

    style HDR fill:#0984e3,color:#fff
    style CTX_ARRAY fill:#6c5ce7,color:#fff
    style TYPE_ARRAY fill:#6c5ce7,color:#fff
```

当一个进程调用 `__system_property_find("debug.myapp.trace")` 时，bionic 库会：

1. 查找 property_info trie 以找到 `debug.*` 的 SELinux 上下文索引
2. 使用该索引打开 `/dev/__properties__/` 下正确的属性区域文件
3. 在该区域内的属性值 trie 中搜索实际值

这种两级查找确保每个 SELinux 上下文映射到其自身的内存映射文件，从而使内核能够在文件级别强制执行读取权限。
## 6.2 属性命名空间

Android 系统属性遵循分层命名约定，前缀决定了属性在可变性（mutability）、持久性（persistence）和访问控制方面的行为。理解这些命名空间对于平台开发至关重要。

### 6.2.1 只读属性（ro.*）

以 `ro.` 开头的属性是“一次写入”的 — 它们只能在启动期间设置，之后无法修改。相关强制逻辑位于 `system/core/init/property_service.cpp` 中：

```c
// Source: system/core/init/property_service.cpp, PropertySet()
static std::optional<uint32_t> PropertySet(const std::string& name,
    const std::string& value, SocketConnection* socket, std::string* error) {
    ...
    prop_info* pi = (prop_info*)__system_property_find(name.c_str());
    if (pi != nullptr) {
        // ro.* properties are actually "write-once".
        if (StartsWith(name, "ro.")) {
            *error = "Read-only property was already set";
            return {PROP_ERROR_READ_ONLY_PROPERTY};
        }
        __system_property_update(pi, value.c_str(), valuelen);
    } else {
        int rc = __system_property_add(name.c_str(), name.size(),
                                        value.c_str(), valuelen);
        ...
    }
    ...
}
```

`ro.*` 属性的关键特性：

- **首次设置后不可变。** 任何尝试设置已存在的 `ro.*` 属性的操作都会返回 `PROP_ERROR_READ_ONLY_PROPERTY`。
- **可以存储长值。** 与可变属性（限制为 91 字节）不同，`ro.*` 属性可以利用长属性（long property）机制存储超过 `PROP_VALUE_MAX` 的值。
- **读取优化。** 由于值在设置后永不改变，读取方可以跳过脏位协议（dirty-bit protocol）。
- **在启动期间设置。** 通常从 `build.prop` 文件、内核命令行（`androidboot.*`）和设备树中加载。

常见的 `ro.*` 属性包括：

| 属性                     | 描述               | 示例值                       |
|--------------------------|--------------------|------------------------------|
| `ro.build.fingerprint`   | 唯一构建标识符     | `google/raven/raven:14/...` |
| `ro.build.type`          | 构建变体           | `userdebug`、`user`、`eng`   |
| `ro.build.version.sdk`   | API 级别           | `34`                         |
| `ro.product.model`       | 设备型号           | `Pixel 6 Pro`                |
| `ro.product.manufacturer`| 设备制造商         | `Google`                     |
| `ro.hardware`            | 硬件平台           | `tensor`                     |
| `ro.debuggable`          | 调试构建标志       | `1` 或 `0`                   |
| `ro.secure`              | 安全强制           | `1`                          |
| `ro.boot.serialno`       | 设备序列号         | （不定）                      |
| `ro.vendor.api_level`    | 供应商 API 级别    | `34`                         |

### 6.2.2 持久属性（persist.*）

以 `persist.` 开头的属性会自动保存到磁盘并在重启后恢复。持久化机制实现在 `system/core/init/persistent_properties.cpp` 中。

存储文件为 `/data/property/persistent_properties`，采用 Protocol Buffer（协议缓冲区）编码：

```c
// Source: system/core/init/persistent_properties.cpp
[[clang::no_destroy]] std::string persistent_property_filename =
    "/data/property/persistent_properties";
```

当设置 `persist.*` 属性时，`PropertySet()` 会触发写入操作：

```c
// Source: system/core/init/property_service.cpp
bool need_persist = StartsWith(name, "persist.") || StartsWith(name, "next_boot.");
if (socket && persistent_properties_loaded && need_persist) {
    if (persist_write_thread) {
        persist_write_thread->Write(name, value, std::move(*socket));
        return {};  // Response sent asynchronously after write completes
    }
    WritePersistentProperty(name, value);
}
```

写入操作会读取整个 protobuf 文件，更新相关条目，然后通过重命名（rename）以原子方式写回：

```c
// Source: system/core/init/persistent_properties.cpp
void WritePersistentProperty(const std::string& name, const std::string& value) {
    auto persistent_properties = LoadPersistentPropertyFile();
    if (!persistent_properties.ok()) {
        // Recover from memory if file is corrupted
        persistent_properties = LoadPersistentPropertiesFromMemory();
    }

    // Find and update, or add new entry
    auto it = std::find_if(...);
    if (it != persistent_properties->mutable_properties()->end()) {
        it->set_value(value);
    } else {
        AddPersistentProperty(name, value, &persistent_properties.value());
    }

    WritePersistentPropertyFile(*persistent_properties);
}
```

写入磁盘使用了标准的原子重命名模式：

```c
// Source: system/core/init/persistent_properties.cpp
Result<void> WritePersistentPropertyFile(
    const PersistentProperties& persistent_properties) {
    const std::string temp_filename = persistent_property_filename + ".tmp";
    unique_fd fd(TEMP_FAILURE_RETRY(
        open(temp_filename.c_str(),
             O_WRONLY | O_CREAT | O_NOFOLLOW | O_TRUNC | O_CLOEXEC, 0600)));
    ...
    std::string serialized_string;
    persistent_properties.SerializeToString(&serialized_string);
    WriteStringToFd(serialized_string, fd);
    fsync(fd.get());
    fd.reset();

    // Atomic rename
    rename(temp_filename.c_str(), persistent_property_filename.c_str());

    // fsync the directory for durability
    auto dir_fd = unique_fd{open(dir.c_str(), O_DIRECTORY | O_RDONLY | O_CLOEXEC)};
    fsync(dir_fd.get());
    return {};
}
```

出于性能考虑，系统提供了异步写入线程。当 `ro.property_service.async_persist_writes` 为 `true` 时，init 会将持久化写入委托给专门的 `PersistWriteThread`：

```c
// Source: system/core/init/property_service.cpp
class PersistWriteThread {
  public:
    void Write(std::string name, std::string value, SocketConnection socket);
  private:
    void Work() {
        while (true) {
            std::tuple<std::string, std::string, SocketConnection> item;
            {
                std::unique_lock<std::mutex> lock(mutex_);
                while (work_.empty()) { cv_.wait(lock); }
                item = std::move(work_.front());
                work_.pop_front();
            }
            WritePersistentProperty(std::get<0>(item), std::get<1>(item));
            NotifyPropertyChange(std::get<0>(item), std::get<1>(item));
            std::get<2>(item).SendUint32(PROP_SUCCESS);
        }
    }
    std::thread thread_;
    std::mutex mutex_;
    std::condition_variable cv_;
    std::deque<std::tuple<std::string, std::string, SocketConnection>> work_;
};
```

### 6.2.3 分阶段属性（next_boot.*）

以 `next_boot.` 为前缀的属性是一种较新的机制，用于暂存在下次重启时生效的属性更改。它们与 `persist.*` 属性存储在同一个 protobuf 文件中，但在启动时，它们会通过替换对应的 `persist.*` 值来“生效”：

```c
// Source: system/core/init/persistent_properties.cpp, LoadPersistentProperties()
auto const staged_prefix = std::string_view("next_boot.");
auto staged_props = std::unordered_map<std::string, std::string>();
for (const auto& property_record : persistent_properties->properties()) {
    auto const& prop_name = property_record.name();
    auto const& prop_value = property_record.value();
    if (StartsWith(prop_name, staged_prefix)) {
        auto actual_prop_name = prop_name.substr(staged_prefix.size());
        staged_props[actual_prop_name] = prop_value;
    }
}
```

例如，将 `next_boot.persist.sys.language` 设置为 `fr` 会导致下次启动时 `persist.sys.language` 变为 `fr`。`next_boot.*` 条目在生效后即被删除。

### 6.2.4 系统属性（sys.*）

`sys.*` 命名空间用于表示当前系统状态的运行时状态属性。这些属性是可变的，且不会在重启后持久保留。常见示例：

| 属性                         | 描述                      |
|------------------------------|---------------------------|
| `sys.boot_completed`         | 启动完成时设置为 `1`      |
| `sys.powerctl`               | 触发重启/关机             |
| `sys.oem_unlock_allowed`     | OEM 解锁策略              |
| `sys.sysctl.extra_free_kbytes` | 内存调优                |

`sys.powerctl` 属性较为特殊 — 设置它会触发设备重启或关机。属性服务会记录设置进程以实现可审计性：

```c
// Source: system/core/init/property_service.cpp
if (name == "sys.powerctl") {
    std::string cmdline_path = StringPrintf("proc/%d/cmdline", cr.pid);
    std::string process_cmdline;
    if (ReadFileToString(cmdline_path, &process_cmdline)) {
        process_log_string = StringPrintf(" (%s)", process_cmdline.c_str());
    }
    LOG(INFO) << "Received sys.powerctl='" << value << "' from pid: "
              << cr.pid << process_log_string;
}
```

### 6.2.5 供应商属性（vendor.*）

`vendor.*` 前缀保留给供应商特定属性使用。这些属性受到随 Project Treble 引入的供应商接口（VINTF）属性命名空间隔离规则的约束。详见第 6.7 节。

### 6.2.6 调试属性（debug.*）

`debug.*` 命名空间对 shell 用户可访问，通常用于开发和调试目的。与系统属性相比，这些属性的 SELinux 策略较为宽松，允许开发者在 `userdebug` 构建中通过 `adb shell setprop` 无需 root 权限即可进行设置。

来自 property_contexts 文件的定义：

```
# Source: system/sepolicy/private/property_contexts
debug.                  u:object_r:debug_prop:s0
debug.db.               u:object_r:debuggerd_prop:s0
```

### 6.2.7 控制属性（ctl.*）

`ctl.*` 命名空间并非普通的属性命名空间 — 这些属性会被属性服务拦截，用以控制 init 服务：

```c
// Source: system/core/init/property_service.cpp
if (StartsWith(name, "ctl.")) {
    return {SendControlMessage(name.c_str() + 4, value, cr.pid, socket, error)};
}
```

设置 `ctl.start=<service_name>` 会启动服务，`ctl.stop=<service_name>` 会停止服务，`ctl.restart=<service_name>` 会重启服务。这些操作的权限检查基于目标服务的 SELinux 上下文。

### 6.2.8 服务状态属性（init.svc.*）

init 会自动维护 `init.svc.<service_name>` 属性，用于反映每个服务的状态：`stopped`（已停止）、`starting`（启动中）、`running`（运行中）、`stopping`（停止中）、`restarting`（重启中）。

### 6.2.9 命名空间行为总结

```mermaid
graph LR
    subgraph "Property Namespace Behaviors"
        RO["ro.*<br/>Write-once<br/>Set at boot<br/>Long values OK<br/>Optimized reads"]
        PERSIST["persist.*<br/>Read-write<br/>Survives reboot<br/>Protobuf storage<br/>Async writes"]
        SYS["sys.*<br/>Read-write<br/>Runtime state<br/>Ephemeral"]
        VENDOR["vendor.*<br/>Read-write<br/>Vendor partition<br/>Treble isolated"]
        DEBUG["debug.*<br/>Read-write<br/>Shell accessible<br/>Dev/debug use"]
        CTL["ctl.*<br/>Write-only<br/>Service control<br/>Not stored"]
        NEXTBOOT["next_boot.*<br/>Staging area<br/>Applied on reboot<br/>Then removed"]
    end

    style RO fill:#00b894,color:#fff
    style PERSIST fill:#0984e3,color:#fff
    style SYS fill:#6c5ce7,color:#fff
    style VENDOR fill:#e17055,color:#fff
    style DEBUG fill:#fdcb6e,color:#333
    style CTL fill:#d63031,color:#fff
    style NEXTBOOT fill:#74b9ff,color:#333
```

---
## 6.3 属性安全上下文与 SELinux 集成

### 6.3.1 property_contexts 文件格式

每个系统属性都通过 `property_contexts` 文件被分配一个 SELinux 安全上下文（SELinux security context）。这些文件将属性名前缀（或完整名称）映射到 SELinux 标签（SELinux labels），并可选择性地指定类型约束。格式如下：

```
<property_name_prefix>    <selinux_context>    [exact]    [type]
```

其中：

- **property_name_prefix**：一个属性名前缀（例如 `debug.`），匹配所有以该字符串开头的属性
- **selinux_context**：SELinux 标签（例如 `u:object_r:debug_prop:s0`）
- **exact**（可选）：如果出现，则只有精确匹配属性名才会生效
- **type**（可选）：类型约束（`string`、`bool`、`int`、`uint`、`enum`）

来自 `system/sepolicy/private/property_contexts` 的示例：

```
# Source: system/sepolicy/private/property_contexts
net.rmnet               u:object_r:net_radio_prop:s0
net.                    u:object_r:system_prop:s0
debug.                  u:object_r:debug_prop:s0
debug.db.               u:object_r:debuggerd_prop:s0
sys.powerctl            u:object_r:powerctl_prop:s0
persist.sys.            u:object_r:system_prop:s0
persist.bluetooth.      u:object_r:bluetooth_prop:s0
ro.build.               u:object_r:build_prop:s0
persist.profcollectd.enabled  u:object_r:profcollectd_enabled_prop:s0  exact  bool
```

请注意匹配优先级：更具体的前缀会覆盖较宽泛的前缀。例如，`debug.db.uid` 会匹配 `debug.db.`（对应 `debuggerd_prop` 上下文），而不是 `debug.`（对应 `debug_prop` 上下文）。

### 6.3.2 分区特定的属性上下文文件

每个分区都可以提供自己的 property_contexts 文件。Init 会按以下顺序加载它们：

```c
// Source: system/core/init/property_service.cpp, CreateSerializedPropertyInfo()
// Platform contexts
"/system/etc/selinux/plat_property_contexts"

// System extension contexts
"/system_ext/etc/selinux/system_ext_property_contexts"

// Vendor contexts
"/vendor/etc/selinux/vendor_property_contexts"

// Product contexts
"/product/etc/selinux/product_property_contexts"

// ODM contexts
"/odm/etc/selinux/odm_property_contexts"
```

所有上下文会在系统启动时被合并成一个序列化前缀树（serialized trie）。这使得每个分区可以在不修改平台策略（platform policy）的情况下为其自身属性定义上下文。

### 6.3.3 属性写入时的 SELinux 强制执行

当进程尝试设置属性时，属性服务会执行 SELinux 访问检查。这通过 `CheckMacPerms` 实现：

```c
// Source: system/core/init/property_service.cpp
static bool CheckMacPerms(const std::string& name, const char* target_context,
                          const char* source_context, const ucred& cr) {
    if (!target_context || !source_context) {
        return false;
    }

    PropertyAuditData audit_data;
    audit_data.name = name.c_str();
    audit_data.cr = &cr;

    auto lock = std::lock_guard{selinux_check_access_lock};
    return selinux_check_access(source_context, target_context,
                                "property_service", "set",
                                &audit_data) == 0;
}
```

检查流程如下：

1. 进程连接到属性服务的套接字（property service socket）。
2. Init 通过 `getpeercon()` 获取进程的 SELinux 上下文。
3. Init 从 property_info 前缀树中查找目标属性的 SELinux 上下文。
4. `selinux_check_access()` 验证 SELinux 策略（SELinux policy）是否允许源上下文对 `property_service` 对象类（object class）执行 `set` 操作，并携带目标上下文。

如果失败，内核审计日志（kernel audit log）会记录一条拒绝信息，并且属性设置操作会返回 `PROP_ERROR_PERMISSION_DENIED`。在 Android 17 中，`CheckPermissions()` 被修改为直接将源上下文和目标上下文嵌入返回给调用者的错误字符串中，这样即使内核的 AVC 日志被审计速率限制器（audit ratelimiter）抑制，失败的 `setprop` 命令也能同时报告这两个上下文：

```c
// Source: system/core/init/property_service.cpp, CheckPermissions()
if (!CheckMacPerms(name, target_context, source_context.c_str(), cr)) {
    // Info about contexts are available also in the selinux denials in the kernel message,
    // but they may be suppressed by the ratelimiter, in which case this log from init can be
    // helpful.
    *error = StringPrintf(
            "SELinux permission check failed "
            "(source_context=%s, target_context=%s)",
            source_context.c_str(), target_context ?: "(null)");
    return PROP_ERROR_PERMISSION_DENIED;
}
```

```mermaid
sequenceDiagram
    participant App as Application
    participant Socket as property_service Socket
    participant PS as PropertyService (init)
    participant SE as SELinux
    participant SHM as Shared Memory

    App->>Socket: connect()
    App->>Socket: send(PROP_MSG_SETPROP2, name, value)

    PS->>Socket: accept4(), getsockopt(SO_PEERCRED)
    PS->>PS: getpeercon() -> source_context
    PS->>PS: property_info_area->GetPropertyInfo(name) -> target_context
    PS->>SE: selinux_check_access(source, target, "property_service", "set")

    alt Permission Granted
        SE-->>PS: 0 (success)
        PS->>PS: CheckType(type, value)
        PS->>SHM: __system_property_update() or __system_property_add()
        PS->>App: SendUint32(PROP_SUCCESS)
    else Permission Denied
        SE-->>PS: -1 (denied)
        PS->>App: SendUint32(PROP_ERROR_PERMISSION_DENIED)
        Note over SE: AVC denial logged to audit
    end
```

### 6.3.4 属性读取时的 SELinux 强制执行

读取访问控制更为微妙。由于读取操作直接从共享内存（shared memory）完成，不涉及 IPC，因此强制执行发生在文件层面——每个 SELinux 上下文在 `/dev/__properties__/` 下都有自己的文件，而内核的文件访问权限决定了进程可以读取哪些上下文对应的属性。

`ContextsSerialized` 实现将每个上下文映射到其自身的属性区域文件（property area file）：

```c
// Source: bionic/libc/system_properties/contexts_serialized.cpp
prop_area* ContextsSerialized::GetPropAreaForName(const char* name) {
    uint32_t index;
    property_info_area_file_->GetPropertyInfoIndexes(name, &index, nullptr);
    if (index == ~0u || index >= num_context_nodes_) {
        return nullptr;
    }
    auto* context_node = &context_nodes_[index];
    if (!context_node->pa()) {
        context_node->Open(false, nullptr);
    }
    return context_node->pa();
}
```

当 `Open()` 尝试对属性区域文件进行 mmap 时，内核会检查调用进程的 SELinux 上下文是否拥有针对该文件 SELinux 标签的 `file { read open map }` 权限。如果进程缺乏相应权限，mmap 会失败，并且该属性就像不存在一样。

### 6.3.5 类型检查

从 Android P 开始，property_contexts 可以指定类型约束。类型检查由属性服务在写入时执行：

```c
// Source: system/core/init/property_service.cpp
uint32_t CheckPermissions(const std::string& name, const std::string& value,
    const std::string& source_context, const ucred& cr, std::string* error) {
    if (!IsLegalPropertyName(name)) {
        *error = "Illegal property name";
        return PROP_ERROR_INVALID_NAME;
    }

    if (StartsWith(name, "ctl.")) {
        if (!CheckControlPropertyPerms(name, value, source_context, cr)) {
            *error = StringPrintf("Invalid permissions to perform '%s' on '%s'",
                                  name.c_str() + 4, value.c_str());
            return PROP_ERROR_HANDLE_CONTROL_MESSAGE;
        }
        return PROP_SUCCESS;
    }

    const char* target_context = nullptr;
    const char* type = nullptr;
    property_info_area->GetPropertyInfo(name.c_str(), &target_context, &type);

    if (!CheckMacPerms(name, target_context, source_context.c_str(), cr)) {
        *error = StringPrintf("SELinux permission check failed "
                              "(source_context=%s, target_context=%s)",
                              source_context.c_str(), target_context ?: "(null)");
        return PROP_ERROR_PERMISSION_DENIED;
    }

    if (!CheckType(type, value)) {
        *error = StringPrintf(
            "Property type check failed, value doesn't match expected type '%s'",
            (type ?: "(null)"));
        return PROP_ERROR_INVALID_VALUE;
    }

    return PROP_SUCCESS;
}
```

`CheckPermissions()` 按顺序经过三道关卡：首先对名称进行合法性检查（`IsLegalPropertyName`），然后——针对 `ctl.` 属性——通过 `CheckControlPropertyPerms()` 进行服务限域权限检查（该函数同时检查旧的 `ctl.<service>` 形式和较新的 `ctl.<action>$<service>` 形式），最后对普通属性执行 SELinux 强制访问控制检查（MAC check）和类型检查。

支持的类型约束：

| 类型 | 有效取值 | 示例 |
|------|-------------|---------|
| `string` | 任意字符串 | `"hello world"` |
| `bool` | `true`、`false`、`1`、`0` | `true` |
| `int` | 有符号整数 | `-42` |
| `uint` | 无符号整数 | `1024` |
| `double` | 浮点数 | `3.14` |
| `enum` | 指定的某个枚举值 | `filtered` |

### 6.3.6 Appcompat 覆写机制

Android 提供了一种“应用兼容性覆写（appcompat override）”机制，允许平台为一个选择加入兼容覆写的进程呈现不同的属性值，而不会影响其他读取者看到的值。该机制的实现分散在 init 和 bionic 中。

在 init 端，只有当平台使用 `WRITE_APPCOMPAT_OVERRIDE_SYSTEM_PROPERTIES` 编译时，才会构建覆写支持。在这种配置下，`CreateSerializedPropertyInfo()` 会将相同的序列化上下文前缀树再次写入一个并行文件夹，使得覆写区域能够共享平台的 SELinux 上下文布局：

```c
// Source: system/core/init/property_service.cpp
[[maybe_unused]] static constexpr char APPCOMPAT_OVERRIDE_PROP_FOLDERNAME[] =
    "/dev/__properties__/appcompat_override";
[[maybe_unused]] static constexpr char APPCOMPAT_OVERRIDE_PROP_TREE_FILE[] =
    "/dev/__properties__/appcompat_override/property_info";

// ... in CreateSerializedPropertyInfo():
#ifdef WRITE_APPCOMPAT_OVERRIDE_SYSTEM_PROPERTIES
    mkdir(APPCOMPAT_OVERRIDE_PROP_FOLDERNAME, S_IRWXU | S_IXGRP | S_IXOTH);
    WriteStringToFile(serialized_contexts, APPCOMPAT_OVERRIDE_PROP_TREE_FILE,
                      0444, 0, 0, false);
    selinux_android_restorecon(APPCOMPAT_OVERRIDE_PROP_TREE_FILE, 0);
#endif
```

实际的名字重写发生在 bionic 端。当进程启用覆写时，`SystemProperties::Find()` 会首先查找请求属性名前加上 `ro.appcompat_override.` 前缀的影子属性；如果该影子属性存在，则将其作为实际属性的返回值返回：

```c
// Source: bionic/libc/system_properties/system_properties.cpp
#define APPCOMPAT_PREFIX "ro.appcompat_override."

const prop_info* SystemProperties::Find(const char* name) {
    ...
    // if appcompat override is enabled, we first try finding the
    // APPCOMPAT_PREFIXed system property.
    if (use_appcompat_override_) {
        const size_t totalLength = strlen(APPCOMPAT_PREFIX) + strlen(name) + 1;
        char* overrideName = static_cast<char*>(alloca(totalLength));
        snprintf(overrideName, totalLength, "%s%s", APPCOMPAT_PREFIX, name);
        const prop_info* override_pi = contexts_->GetPropAreaForName(overrideName)
            ? /* lookup overrideName */ : nullptr;
        if (override_pi) return override_pi;
    }
    // Fall through to the normal lookup of `name`.
    ...
}
```

因此，一个启用了覆写的进程读取 `ro.some.flag` 时，会透明地获取到 `ro.appcompat_override.ro.some.flag` 的值（如果已写入），而所有其他进程仍会看到未加前缀的原值。这就是平台能够为一个特定选择加入的读取者提供按应用兼容性定制值的实现方式。
## 6.4 Init中的属性服务（PropertyService）

### 6.4.1 初始化序列

在init的第二阶段，属性服务分两步初始化。完整的初始化流程如下：

```mermaid
flowchart TD
    A["PropertyInit()"] --> B["mkdir /dev/__properties__"]
    B --> C["CreateSerializedPropertyInfo()<br/>Load all property_contexts<br/>Build and serialize trie"]
    C --> D["__system_property_area_init()<br/>Create shared memory files"]
    D --> E["property_info_area.LoadDefaultPath()<br/>Load serialized property_info"]
    E --> F["ProcessKernelDt()<br/>Read device tree properties"]
    F --> G["ProcessBootconfig()<br/>Read bootconfig properties"]
    G --> H["ProcessKernelCmdline()<br/>Parse androidboot.* from cmdline"]
    H --> I["ExportKernelBootProps()<br/>Map ro.boot.* to legacy names"]
    I --> J["PropertyLoadBootDefaults()<br/>Load all build.prop files"]
    J --> K["PropertyLoadDerivedDefaults()<br/>Derive computed properties"]

    L["StartPropertyService()"] --> M["InitPropertySet ro.property_service.version=2"]
    M --> N["socketpair() for init communication"]
    N --> O["StartThread property_service_for_system<br/>mode=0660 gid=AID_SYSTEM"]
    O --> P["StartThread property_service<br/>mode=0666 gid=0"]
    P --> Q["Start PersistWriteThread<br/>(if async_persist_writes)"]

    style A fill:#0984e3,color:#fff
    style L fill:#0984e3,color:#fff
```

### 6.4.2 加载启动属性

`PropertyLoadBootDefaults()` 函数负责按正确顺序加载所有属性文件。该顺序至关重要，因为后面（更具体）分区中定义的属性会覆盖前面（更通用）分区中定义的属性：

```c
// Source: system/core/init/property_service.cpp
void PropertyLoadBootDefaults() {
    std::map<std::string, std::string> properties;

    // Phase 1: Second stage ramdisk properties
    LoadPropertiesFromSecondStageRes(&properties);

    // Phase 2: System partition (lowest precedence among partitions)
    load_properties_from_file("/system/build.prop", nullptr, &properties);

    // Phase 3: System extension partition
    load_properties_from_partition("system_ext", 30);

    // Phase 4: System DLKM
    load_properties_from_file("/system_dlkm/etc/build.prop", nullptr, &properties);

    // Phase 5: Vendor partition
    load_properties_from_file("/vendor/default.prop", nullptr, &properties);
    load_properties_from_file("/vendor/build.prop", nullptr, &properties);

    // Phase 6: Vendor DLKM
    load_properties_from_file("/vendor_dlkm/etc/build.prop", nullptr, &properties);

    // Phase 7: ODM DLKM
    load_properties_from_file("/odm_dlkm/etc/build.prop", nullptr, &properties);

    // Phase 8: ODM partition
    load_properties_from_partition("odm", 28);

    // Phase 9: Product partition (highest precedence)
    load_properties_from_partition("product", 30);

    // Phase 10: Debug ramdisk properties (if present)
    if (access(kDebugRamdiskProp, R_OK) == 0) {
        load_properties_from_file(kDebugRamdiskProp, nullptr, &properties);
    }

    // Commit all properties to shared memory
    for (const auto& [name, value] : properties) {
        std::string error;
        PropertySetNoSocket(name, value, &error);
    }

    // Derive composed properties
    property_initialize_ro_product_props();
    property_derive_build_fingerprint();
    property_initialize_ro_cpu_abilist();
    property_initialize_ro_vendor_api_level();
    update_sys_usb_config();
}
```

从低到高的优先级顺序为：

1. `system/build.prop`
2. `system_ext/etc/build.prop`
3. `system_dlkm/etc/build.prop`
4. `vendor/default.prop` 和 `vendor/build.prop`
5. `vendor_dlkm/etc/build.prop`
6. `odm_dlkm/etc/build.prop`
7. `odm/etc/build.prop`
8. `product/etc/build.prop`

### 6.4.3 内核命令行处理

init 会将内核命令行和 bootconfig 中的 `androidboot.*` 参数转换成 `ro.boot.*` 属性：

```c
// Source: system/core/init/property_service.cpp
constexpr auto ANDROIDBOOT_PREFIX = "androidboot."sv;

static void ProcessKernelCmdline() {
    android::fs_mgr::ImportKernelCmdline(
        [&](const std::string& key, const std::string& value) {
            if (StartsWith(key, ANDROIDBOOT_PREFIX)) {
                InitPropertySet("ro.boot." + key.substr(ANDROIDBOOT_PREFIX.size()),
                                value);
            }
        });
}

static void ProcessBootconfig() {
    android::fs_mgr::ImportBootconfig(
        [&](const std::string& key, const std::string& value) {
            if (StartsWith(key, ANDROIDBOOT_PREFIX)) {
                InitPropertySet("ro.boot." + key.substr(ANDROIDBOOT_PREFIX.size()),
                                value);
            }
        });
}
```

加载 `ro.boot.*` 属性后，`ExportKernelBootProps` 会创建历史别名：

```c
// Source: system/core/init/property_service.cpp
static void ExportKernelBootProps() {
    constexpr const char* UNSET = "";
    struct {
        const char* src_prop;
        const char* dst_prop;
        const char* default_value;
    } prop_map[] = {
        { "ro.boot.serialno",   "ro.serialno",   UNSET,     },
        { "ro.boot.mode",       "ro.bootmode",   "unknown", },
        { "ro.boot.baseband",   "ro.baseband",   "unknown", },
        { "ro.boot.bootloader", "ro.bootloader", "unknown", },
        { "ro.boot.hardware",   "ro.hardware",   "unknown", },
        { "ro.boot.revision",   "ro.revision",   "0",       },
    };
    for (const auto& prop : prop_map) {
        std::string value = GetProperty(prop.src_prop, prop.default_value);
        if (value != UNSET) InitPropertySet(prop.dst_prop, value);
    }
}
```

`ro.boot.serialno` 的 `UNSET` 哨兵值表示，只有当内核命令行确实提供了序列号时，init 才会创建历史别名 `ro.serialno`；如果序列号为空，则 `ro.serialno` 保持未定义状态，而不会设为空白字符串。

### 6.4.4 基于套接字的写入API

属性服务通过两个 Unix 域套接字（Unix domain socket）接受写入请求：

```c
// Source: system/core/init/property_service.cpp
void StartPropertyService(int* epoll_socket) {
    InitPropertySet("ro.property_service.version", "2");

    int sockets[2];
    socketpair(AF_UNIX, SOCK_SEQPACKET | SOCK_CLOEXEC, 0, sockets);
    *epoll_socket = from_init_socket = sockets[0];
    init_socket = sockets[1];

    StartSendingMessages();

    // Socket for system processes (mode=0660, gid=system)
    StartThread(PROP_SERVICE_FOR_SYSTEM_NAME, 0660, AID_SYSTEM,
                property_service_for_system_thread, true);

    // Socket for all processes (mode=0666, gid=0)
    StartThread(PROP_SERVICE_NAME, 0666, 0,
                property_service_thread, false);
    ...
}
```

会创建两个套接字：

- **`property_service_for_system`**（权限模式 0660）：仅限系统组进程访问。该套接字还监听 init 内部消息（例如加载持久化属性）。
- **`property_service`**（权限模式 0666）：所有进程均可访问。这是通用的属性设置套接字。

每个套接字在 epoll 循环中运行自己的线程：

```c
// Source: system/core/init/property_service.cpp
static void PropertyServiceThread(int fd, bool listen_init) {
    Epoll epoll;
    epoll.Open();
    epoll.RegisterHandler(fd, std::bind(handle_property_set_fd, fd));

    if (listen_init) {
        epoll.RegisterHandler(init_socket, HandleInitSocket);
    }

    while (true) {
        auto epoll_result = epoll.Wait(std::nullopt);
        ...
    }
}
```

### 6.4.5 通信协议

属性设置的协议使用两种消息类型：

**PROP_MSG_SETPROP（旧版）：**
```
[uint32_t cmd=1] [char name[PROP_NAME_MAX]] [char value[PROP_VALUE_MAX]]
```
固定大小的字段，无响应。旧版 bionic 使用该类型。

**PROP_MSG_SETPROP2（当前版本）：**
```
[uint32_t cmd=2] [uint32_t name_len] [char name[]] [uint32_t value_len] [char value[]]
```
带长度前缀的字符串，并包含 uint32 响应码。

```c
// Source: system/core/init/property_service.cpp
static void handle_property_set_fd(int fd) {
    static constexpr uint32_t kDefaultSocketTimeout = 5000; /* ms */

    int s = accept4(fd, nullptr, nullptr, SOCK_CLOEXEC);
    ...
    ucred cr;
    socklen_t cr_size = sizeof(cr);
    getsockopt(s, SOL_SOCKET, SO_PEERCRED, &cr, &cr_size);

    SocketConnection socket(s, cr);
    uint32_t timeout_ms = kDefaultSocketTimeout;

    uint32_t cmd = 0;
    socket.RecvUint32(&cmd, &timeout_ms);

    switch (cmd) {
    case PROP_MSG_SETPROP: {
        char prop_name[PROP_NAME_MAX];
        char prop_value[PROP_VALUE_MAX];
        socket.RecvChars(prop_name, PROP_NAME_MAX, &timeout_ms);
        socket.RecvChars(prop_value, PROP_VALUE_MAX, &timeout_ms);
        ...
        HandlePropertySetNoSocket(prop_name, prop_value, source_context, cr, &error);
        break;
    }
    case PROP_MSG_SETPROP2: {
        std::string name, value;
        socket.RecvString(&name, &timeout_ms);
        socket.RecvString(&value, &timeout_ms);
        ...
        auto result = HandlePropertySet(name, value, source_context, cr,
                                         &socket, &error);
        if (result) socket.SendUint32(*result);
        break;
    }
    }
}
```

### 6.4.6 属性变更通知

当属性发生变化时，init 可以触发在 `.rc` 文件中定义的动作。每次成功设置属性后，都会调用 `PropertyChanged` 函数：

```c
// Source: system/core/init/property_service.cpp
void NotifyPropertyChange(const std::string& name, const std::string& value) {
    auto lock = std::lock_guard{accept_messages_lock};
    if (accept_messages) {
        PropertyChanged(name, value);
    }
}
```

这支持像下面这样的 `.rc` 文件触发器：

```
on property:sys.boot_completed=1
    start post_boot_service

on property:ro.debuggable=1
    start adbd
```

### 6.4.7 加载持久化属性

持久化属性在 `/data` 挂载后加载。系统套接字线程通过 init 主循环发来的 protobuf 消息来处理此过程：

```c
// Source: system/core/init/property_service.cpp
static void HandleInitSocket() {
    auto message = ReadMessage(init_socket);
    auto init_message = InitMessage{};
    init_message.ParseFromString(*message);

    switch (init_message.msg_case()) {
    case InitMessage::kLoadPersistentProperties: {
        load_override_properties();

        auto persistent_properties = LoadPersistentProperties();
        for (const auto& property_record : persistent_properties.properties()) {
            InitPropertySet(property_record.name(), property_record.value());
        }

        // Enable debug features if debug ramdisk was used
        if (android::base::GetBoolProperty("ro.force.debuggable", false)) {
            update_sys_usb_config();
        }

        InitPropertySet("ro.persistent_properties.ready", "true");
        persistent_properties_loaded = true;
        break;
    }
    }
}
```

旧版持久化属性格式将单个文件存储在 `/data/property/` 目录下（每个属性一个文件）。现代 Android 使用单个 protobuf 文件。迁移过程以透明方式完成：

```c
// Source: system/core/init/persistent_properties.cpp
PersistentProperties LoadPersistentProperties() {
    auto persistent_properties = LoadPersistentPropertyFile();
    if (!persistent_properties.ok()) {
        // Fallback to legacy directory format
        persistent_properties = LoadLegacyPersistentProperties();
        if (persistent_properties.ok()) {
            // Migrate to new format
            WritePersistentPropertyFile(*persistent_properties);
            RemoveLegacyPersistentPropertyFiles();
        }
    }
    ...
}
```

---
## 6.5 SystemProperties Java API

### 6.5.1 隐藏 API（Hidden API）

系统属性（System Properties）的 Java 接口由 `android.os.SystemProperties` 提供，位于 `frameworks/base/core/java/android/os/SystemProperties.java`。该类被标注了 `@SystemApi` 和 `@hide` 注解，意味着它不属于公开 SDK（Public SDK）的一部分，但对平台代码和使用了系统 SDK（System SDK）的应用可用：

```java
// Source: frameworks/base/core/java/android/os/SystemProperties.java
@SystemApi
@RavenwoodKeepWholeClass
public class SystemProperties {
    private static final String TAG = "SystemProperties";

    public static final int PROP_VALUE_MAX = 91;
    ...
}
```

### 6.5.2 获取方法（Get Methods）

该类提供了多个带类型的 getter 方法：

```java
// Source: frameworks/base/core/java/android/os/SystemProperties.java

// String get with empty default
@NonNull @SystemApi
public static String get(@NonNull String key) {
    if (TRACK_KEY_ACCESS) onKeyAccess(key);
    return native_get(key);
}

// String get with custom default
@NonNull @SystemApi
public static String get(@NonNull String key, @Nullable String def) {
    if (TRACK_KEY_ACCESS) onKeyAccess(key);
    return native_get(key, def);
}

// Integer get
@SystemApi
public static int getInt(@NonNull String key, int def) {
    if (TRACK_KEY_ACCESS) onKeyAccess(key);
    return native_get_int(key, def);
}

// Long get
@SystemApi
public static long getLong(@NonNull String key, long def) {
    if (TRACK_KEY_ACCESS) onKeyAccess(key);
    return native_get_long(key, def);
}

// Boolean get -- accepts: y/yes/1/true/on and n/no/0/false/off
@SystemApi
public static boolean getBoolean(@NonNull String key, boolean def) {
    if (TRACK_KEY_ACCESS) onKeyAccess(key);
    return native_get_boolean(key, def);
}
```

原生方法（Native Methods）声明时使用了 JNI 优化注解：

```java
@FastNative
private static native String native_get(String key, String def);
@FastNative
private static native int native_get_int(String key, int def);
@FastNative
private static native long native_get_long(String key, long def);
@FastNative
private static native boolean native_get_boolean(String key, boolean def);
```

`@FastNative` 注解表示这些是“快速”JNI 调用，可以跳过标准 JNI 开销。它们可以直接调用 bionic 的 `__system_property_find()` 和 `__system_property_read()`，而这些调用本质上只是共享内存查找。

### 6.5.3 设置方法（Set Method）

`set` 方法特别值得注意的是，它没有被标注 `@FastNative`：

```java
// _NOT_ FastNative: native_set performs IPC and can block
@UnsupportedAppUsage(maxTargetSdk = Build.VERSION_CODES.P)
private static native void native_set(String key, String def);

@UnsupportedAppUsage
public static void set(@NonNull String key, @Nullable String val) {
    if (val != null && !key.startsWith("ro.") &&
        val.getBytes(StandardCharsets.UTF_8).length > PROP_VALUE_MAX) {
        throw new IllegalArgumentException(
            "value of system property '" + key + "' is longer than "
            + PROP_VALUE_MAX + " bytes: " + val);
    }
    if (TRACK_KEY_ACCESS) onKeyAccess(key);
    native_set(key, val);
}
```

`set()` 方法通过 Unix 域套接字（Unix Domain Socket）与属性服务（Property Service）进行进程间通信（IPC），因此可能会阻塞。值的长度校验（91 字节）在 Java 层、原生调用之前强制执行，但仅针对非 `ro.*` 属性（因为这些属性可以使用长属性机制）。

### 6.5.4 基于句柄的优化访问（Handle-Based Optimized Access）

对于频繁读取的属性，该类提供了一种 `Handle` 机制，缓存来自 bionic 的 `prop_info` 指针：

```java
// Source: frameworks/base/core/java/android/os/SystemProperties.java

@Nullable
public static Handle find(@NonNull String name) {
    long nativeHandle = native_find(name);
    if (nativeHandle == 0) {
        return null;
    }
    return new Handle(nativeHandle);
}

public static final class Handle {
    private final long mNativeHandle;

    @NonNull public String get() {
        return native_get(mNativeHandle);
    }

    public int getInt(int def) {
        return native_get_int(mNativeHandle, def);
    }

    public long getLong(long def) {
        return native_get_long(mNativeHandle, def);
    }

    public boolean getBoolean(boolean def) {
        return native_get_boolean(mNativeHandle, def);
    }

    private Handle(long nativeHandle) {
        mNativeHandle = nativeHandle;
    }
}
```

`native_find()` 调用返回共享内存中 `prop_info` 的指针。通过缓存这个句柄，后续通过 `native_get(long handle)` 读取时，可以完全绕过 Trie 树查找，直接访问属性的内存位置。基于句柄的 getter 方法在整数/布尔类型上被标注了 `@CriticalNative`，它比 `@FastNative` 更快，因为它完全跳过了 JNI 环境（JNI Environment）的设置。

### 6.5.5 变更回调（Change Callbacks）

应用可以注册回调，以便在任何属性发生变化时收到通知：

```java
// Source: frameworks/base/core/java/android/os/SystemProperties.java

@UnsupportedAppUsage
private static final ArrayList<Runnable> sChangeCallbacks = new ArrayList<Runnable>();

@UnsupportedAppUsage
public static void addChangeCallback(@NonNull Runnable callback) {
    synchronized (sChangeCallbacks) {
        if (sChangeCallbacks.size() == 0) {
            native_add_change_callback();
        }
        sChangeCallbacks.add(callback);
    }
}

// Called from native code when any property changes
private static void callChangeCallbacks() {
    ArrayList<Runnable> callbacks = null;
    synchronized (sChangeCallbacks) {
        if (sChangeCallbacks.size() == 0) return;
        callbacks = new ArrayList<Runnable>(sChangeCallbacks);
    }
    final long token = Binder.clearCallingIdentity();
    try {
        for (int i = 0; i < callbacks.size(); i++) {
            try {
                callbacks.get(i).run();
            } catch (Throwable t) {
                Log.e(TAG, "Exception in SystemProperties change callback", t);
            }
        }
    } finally {
        Binder.restoreCallingIdentity(token);
    }
}
```

原生变更回调机制在底层使用了 `__system_property_wait_any()`，它会在一个 futex（快速用户空间互斥锁）上阻塞，直到全局区域序列号发生变化。

### 6.5.6 摘要方法（Digest Method）

`digestOf` 方法为一组属性值计算 SHA-1 哈希，用于检测配置变更：

```java
// Source: frameworks/base/core/java/android/os/SystemProperties.java
public static @NonNull String digestOf(@NonNull String... keys) {
    Arrays.sort(keys);
    try {
        final MessageDigest digest = MessageDigest.getInstance("SHA-1");
        for (String key : keys) {
            final String item = key + "=" + get(key) + "\n";
            digest.update(item.getBytes(StandardCharsets.UTF_8));
        }
        return HexEncoding.encodeToString(digest.digest()).toLowerCase();
    } catch (NoSuchAlgorithmException e) {
        throw new RuntimeException(e);
    }
}
```

### 6.5.7 NDK 与原生访问（NDK and Native Access）

对于 NDK（原生开发工具包）应用，公开的 C API 如下：

```c
// sys/system_properties.h (NDK header)
int __system_property_get(const char* name, char* value);
const prop_info* __system_property_find(const char* name);
void __system_property_read_callback(
    const prop_info* pi,
    void (*callback)(void* cookie, const char* name,
                     const char* value, uint32_t serial),
    void* cookie);
int __system_property_foreach(
    void (*propfn)(const prop_info* pi, void* cookie),
    void* cookie);
bool __system_property_wait(
    const prop_info* pi, uint32_t old_serial,
    uint32_t* new_serial_ptr, const timespec* relative_timeout);
```

当需要设置属性时，NDK 提供了更高层级的 `android-base` 库：

```c
// android-base/properties.h
namespace android::base {
    std::string GetProperty(const std::string& key, const std::string& default_value);
    bool GetBoolProperty(const std::string& key, bool default_value);
    int GetIntProperty(const std::string& key, int default_value);
    bool SetProperty(const std::string& key, const std::string& value);
    bool WaitForProperty(const std::string& key, const std::string& expected_value,
                         std::chrono::milliseconds relative_timeout);
    bool WaitForPropertyCreation(const std::string& key,
                                  std::chrono::milliseconds relative_timeout);
}
```

### 6.5.8 UnsupportedAppUsage 与灰名单（Greylist）

许多 `SystemProperties` 方法被标注了 `@UnsupportedAppUsage`，这意味着第三方应用历史上曾通过反射访问它们。从 Android P 开始，对隐藏 API 的访问受到限制。这些注解记录了哪些 API 曾被应用使用，以及在哪个 SDK 级别被屏蔽：

```java
@UnsupportedAppUsage(maxTargetSdk = Build.VERSION_CODES.P)
private static native String native_get(String key, String def);
```

这意味着面向 API 28（Pie）或更高版本的应用不能通过反射调用 `native_get`。面向第三方应用的正式替代方案是 `sysprop_library` 机制（见第 6.6 节）。
## 6.6 Soong 中的 sysprop_library

### 6.6.1 动机：作为 API 的类型化属性（Typed Properties）

传统的属性机制在跨分区通信时存在若干局限：

1. **没有类型安全。** 所有值都是字符串；调用者必须手动解析和验证。
2. **没有 API 追踪。** 当属性重命名或其期望的值变化时，没有机制去检测不兼容变更。
3. **没有代码生成。** 每个调用者都要编写自己的 get/set 样板代码。
4. **没有所有权模型。** 不清楚哪个分区“拥有”某个属性。

Soong 中的 `sysprop_library` 模块类型解决了以上所有问题。它在 `.sysprop` 文件中定义属性，生成 Java、C++ 和 Rust 的类型安全访问器库，并强制执行 API 兼容性。

### 6.6.2 .sysprop 文件格式

属性在一个 `.sysprop` 文件中使用 protobuf 文本格式定义。以下是一个来自 `system/libsysprop/srcs/android/sysprop/BluetoothProperties.sysprop` 的示例：

```protobuf
# Source: system/libsysprop/srcs/android/sysprop/BluetoothProperties.sysprop
module: "android.sysprop.BluetoothProperties"
owner: Platform

prop {
    api_name: "snoop_default_mode"
    type: Enum
    scope: Public
    access: ReadWrite
    enum_values: "empty|disabled|filtered|full"
    prop_name: "persist.bluetooth.btsnoopdefaultmode"
}

prop {
    api_name: "factory_reset"
    type: Boolean
    scope: Public
    access: ReadWrite
    prop_name: "persist.bluetooth.factoryreset"
}

prop {
    api_name: "isGapLePrivacyEnabled"
    type: Boolean
    scope: Public
    access: Readonly
    prop_name: "bluetooth.core.gap.le.privacy.enabled"
}

prop {
    api_name: "getClassOfDevice"
    type: UIntList
    scope: Public
    access: Readonly
    prop_name: "bluetooth.device.class_of_device"
}
```

每个 `prop` 块指定以下内容：

| 字段 | 描述 | 取值 |
|-------|-------------|--------|
| `api_name` | 生成的方法名 | 任意有效标识符 |
| `type` | 属性值类型 | `Boolean`, `Integer`, `Long`, `Double`, `String`, `Enum`, `UInt`, `UIntList`, `IntList`, `StringList`, ... |
| `scope` | 可见范围 | `Public`（稳定 API）、`Internal`（实现细节） |
| `access` | 读写访问权限 | `Readonly`, `Writeonce`, `ReadWrite` |
| `prop_name` | 实际的属性键 | 例如 `persist.bluetooth.factoryreset` |
| `enum_values` | 对于 Enum 类型 | 竖线分隔的值 |
| `integer_as_bool` | 将整数解释为布尔值 | `true` / `false` |
| `deprecated` | 将访问器标记为弃用 | `true` / `false` |
| `legacy_prop_name` | 如果 `prop_name` 未设置，回退到此键 | 例如旧的键名 |
| `default_value` | 属性未设置时返回的值 | 例如 `true`, `123` |

完整的字段集在 `system/tools/sysprop/sysprop.proto` 的 `Property` 消息中声明。其中两个字段是较新的：
`legacy_prop_name` 允许重命名的属性作为后备继续读取旧键，而 `default_value`（作为字段 10 添加）改变了所生成 getter 的形态，下一节会介绍。

### 6.6.3 Android.bp 中的模块定义

一个 `sysprop_library` 在 `Android.bp` 文件中声明：

```json
sysprop_library {
    name: "PlatformProperties",
    srcs: ["*.sysprop"],
    property_owner: "Platform",
    vendor_available: true,
    api_packages: ["android.sysprop"],
}
```

`property_owner` 字段控制跨分区访问：

```go
// Source: build/soong/sysprop/sysprop_library.go
switch m.Owner() {
case "Platform":
    // Every partition can access platform-defined properties
    isOwnerPlatform = true
case "Vendor":
    // System can't access vendor's properties
    if installedInSystem {
        ctx.ModuleErrorf("System can't access sysprop_library owned by Vendor")
    }
case "Odm":
    // Only vendor can access Odm-defined properties
    if !installedInVendorOrOdm {
        ctx.ModuleErrorf("Odm-defined properties should be accessed only in "
            + "Vendor or Odm")
    }
}
```

### 6.6.4 代码生成

当定义一个 `sysprop_library` 模块时，Soong 通过 `syspropLibraryHook` 自动创建多个子模块：

```go
// Source: build/soong/sysprop/sysprop_library.go
func syspropLibraryHook(ctx android.LoadHookContext, m *syspropLibrary) {
    ...
    // 1. C++ implementation library (lib<name>)
    ctx.CreateModule(cc.LibraryFactory, &ccProps)

    // 2. Java source generator
    ctx.CreateModule(syspropJavaGenFactory, &syspropGenProperties{
        Srcs:  m.properties.Srcs,
        Scope: scope,
        Name:  proptools.StringPtr(m.javaGenModuleName()),
    })

    // 3. Java implementation library
    ctx.CreateModule(java.LibraryFactory, &javaLibraryProperties{
        Name: proptools.StringPtr(m.BaseModuleName()),
        Srcs: []string{":" + m.javaGenModuleName()},
    })

    // 4. Public Java stub (if platform-owned and installed in system)
    if isOwnerPlatform && installedInSystem {
        ctx.CreateModule(syspropJavaGenFactory, ...)   // public scope
        ctx.CreateModule(java.LibraryFactory, ...)     // public stub
    }

    // 5. Rust implementation library
    ctx.CreateModule(syspropRustGenFactory, &rustProps)
    ...
}
```

```mermaid
graph TB
    SYSPROP[".sysprop file<br/>BluetoothProperties.sysprop"]

    subgraph "Generated Modules"
        CC_LIB["C++ Library<br/>libPlatformProperties<br/>(cc_library)"]
        JAVA_GEN["Java Source Gen<br/>PlatformProperties_java_gen<br/>(syspropJavaGenRule)"]
        JAVA_LIB["Java Library<br/>PlatformProperties<br/>(java_library)"]
        JAVA_PUB["Java Public Stub<br/>PlatformProperties_public<br/>(java_library)"]
        RUST_LIB["Rust Library<br/>libplatformproperties_rust<br/>(rust_library)"]
    end

    SYSPROP -->|"sysprop_cc"| CC_LIB
    SYSPROP -->|"sysprop_java"| JAVA_GEN
    JAVA_GEN -->|"srcjar"| JAVA_LIB
    SYSPROP -->|"sysprop_java (public scope)"| JAVA_PUB
    SYSPROP -->|"sysprop_rust"| RUST_LIB

    subgraph "API Management"
        CURRENT["api/PlatformProperties-current.txt"]
        LATEST["api/PlatformProperties-latest.txt"]
        DUMP["API dump"]
        CHECK["API compatibility check"]
    end

    SYSPROP --> DUMP
    DUMP --> CHECK
    CHECK --> CURRENT
    CHECK --> LATEST

    style SYSPROP fill:#00b894,color:#fff
    style CC_LIB fill:#0984e3,color:#fff
    style JAVA_LIB fill:#e17055,color:#fff
    style RUST_LIB fill:#d63031,color:#fff
```

### 6.6.5 生成的 Java 代码

对于如下定义的属性：

```protobuf
prop {
    api_name: "snoop_default_mode"
    type: Enum
    scope: Public
    access: ReadWrite
    enum_values: "empty|disabled|filtered|full"
    prop_name: "persist.bluetooth.btsnoopdefaultmode"
}
```

生成的 Java 代码大致如下：

```java
package android.sysprop;

public final class BluetoothProperties {
    // Enum type
    public enum snoop_default_mode_values {
        EMPTY("empty"),
        DISABLED("disabled"),
        FILTERED("filtered"),
        FULL("full");
        ...
    }

    // Getter
    public static Optional<snoop_default_mode_values> snoop_default_mode() {
        String value = SystemProperties.get("persist.bluetooth.btsnoopdefaultmode");
        return snoop_default_mode_values.tryParse(value);
    }

    // Setter (because access: ReadWrite)
    public static void snoop_default_mode(snoop_default_mode_values value) {
        SystemProperties.set("persist.bluetooth.btsnoopdefaultmode",
                              value.getPropValue());
    }
}
```

### 6.6.6 生成的 C++ 代码

对应的 C++ 代码生成：

```cpp
namespace android::sysprop {

// Getter returning std::optional
std::optional<std::string> snoop_default_mode();

// Setter returning Result<void>
android::base::Result<void> snoop_default_mode(const std::string& value);

}  // namespace android::sysprop
```

### 6.6.7 生成代码中的作用域与访问控制

`scope` 字段控制生成什么：

- **`Public`**：该属性同时出现在内部库和公共生成库中。它被视为稳定 API，必须通过兼容性检查。
- **`Internal`**：该属性只出现在内部库中。不属于稳定 API 表面。

`access` 字段控制生成哪些方法：

- **`Readonly`**：仅生成 getter。属性名通常不以 `persist.` 开头，并在构建时或启动期间设置。
- **`Writeonce`**：getter 和 setter 都生成，但 setter 被文档说明为一次性使用（用于 `ro.*` 属性）。
- **`ReadWrite`**：getter 和 setter 都生成。

### 6.6.8 API 稳定性（Android 17 简化）

历史上，`sysprop_library` 通过双文件检查来强制 API 稳定性：每个模块签入一个 `api/<name>-current.txt` 和一个 `api/<name>-latest.txt`，然后 `GenerateAndroidBuildActions()` 从 `.sysprop` 源文件导出 API 并与这两个文件比较（与 `current.txt` 必须一致，与 `latest.txt` 必须向后兼容）。重命名属性、更改其类型或删除属性会导致构建失败，除非签入的文本文件被重新生成。

Android 17 移除了该机制。“Remove sysprop as API txt files”更改删除了 `system/libsysprop` 下的每个模块的 `api/*-current.txt` / `*-latest.txt` 文件（现在树中已没有此类文件），并从 Soong 中剥离了导出并比较的逻辑。在 17 中，`sysprop_library` 的 `GenerateAndroidBuildActions()` 除了验证每个源文件确实是 `.sysprop` 文件外不做任何事：

```go
// Source: build/soong/sysprop/sysprop_library.go
// GenerateAndroidBuildActions of sysprop_library handles API dump and API check.
// generated java_library will depend on these API files.
func (m *syspropLibrary) GenerateAndroidBuildActions(ctx android.ModuleContext) {
    srcs := android.PathsForModuleSrc(ctx, m.properties.Srcs)
    for _, syspropFile := range srcs {
        if syspropFile.Ext() != ".sysprop" {
            ctx.PropertyErrorf("srcs", "srcs contains non-sysprop file %q",
                               syspropFile.String())
        }
    }
    if ctx.Failed() {
        return
    }
}
```

`sysprop_library` 所暴露的构建期 API 表面现在完全由每个 `.sysprop` 条目中的 `scope` 字段（见 6.6.7 节）和跨分区的 `property_owner` 规则（见 6.6.3 节）来控制，而不是通过签入的 API 快照。模块上的 `Api_packages` 属性仍然命名被文档化并作为 API 公开的包：

```go
// Source: build/soong/sysprop/sysprop_library.go
type syspropLibraryProperties struct {
    // Determine who owns this sysprop library. Possible values are
    // "Platform", "Vendor", or "Odm"
    Property_owner string

    // list of package names that will be documented and publicized as API
    Api_packages []string
    ...
}
```

旧设计的残余保留在源码中：内部的 `syspropJavaGenRule` 仍然带有一个 `CheckApiFileTimeStamp` 字段，但它不再连接到任何导出并比较的命令。对开发者来说，实际效果是编辑 `.sysprop` 文件不再需要单独的 `m <module>-dump-api` 步骤来刷新签入的 API 文本。

### 6.6.9 与 property_contexts 的集成

`sysprop_library` 模块自动集成到属性类型检查系统中。所有 sysprop 库的列表在构建时收集：

```go
// Source: build/soong/sysprop/sysprop_library.go
if m.ExportedToMake() {
    syspropLibrariesLock.Lock()
    defer syspropLibrariesLock.Unlock()

    libraries := syspropLibraries(ctx.Config())
    *libraries = append(*libraries, "//"+ctx.ModuleDir()+":"+ctx.ModuleName())
}
```

这个列表被 property_contexts 构建规则使用，以确保 property_contexts 中的类型约束与 `.sysprop` 文件中声明的约束相匹配。

### 6.6.10 生成访问器中的默认值

一个 `.sysprop` 属性在定义上是“未设置”的，直到有东西写入它。历史上每个生成的 getter 返回一个 `Optional` / `std::optional`，调用者必须用其自己的后备值来解包。Android 17 为属性模式添加了一个 `default_value` 字段，使得后备值可以存在于 `.sysprop` 定义本身中，并且代码生成器将其嵌入到访问器中。

该字段是 `Property` 消息中的 `default_value`（字段 10）：

```protobuf
# Source: system/tools/sysprop/sysprop.proto
message Property {
  string api_name = 1;
  Type type = 2;
  Access access = 3;
  Scope scope = 4;
  string prop_name = 5;
  string enum_values = 6;
  bool integer_as_bool = 7;
  bool deprecated = 8;
  string legacy_prop_name = 9;
  string default_value = 10;
}
```

当为非列表属性设置 `default_value` 时，Java 生成器将 getter 的返回类型从 `Optional<T>` 改为普通的 `T`：它读取属性，如果结果为空字符串（即属性未设置），则在解析前替换成默认值，然后直接通过 `.orElse(null)` 返回解析后的值：

```cpp
// Source: system/tools/sysprop/JavaGen.cpp
if (prop.default_value().empty()) {
  writer.Write("public static Optional<%s> %s() {\n", prop_type.c_str(),
               prop_id.c_str());
} else {
  // With a default, the accessor returns T, not Optional<T>.
  writer.Write("public static %s %s() {\n", prop_type.c_str(), prop_id.c_str());
}
...
writer.Write("String value = SystemProperties.get(\"%s\");\n",
             prop.prop_name().c_str());
...
if (!prop.default_value().empty()) {
  writer.Write("if (\"\".equals(value)) {\n");
  writer.Indent();
  writer.Write("value = \"%s\";\n", prop.default_value().c_str());
  writer.Dedent();
  writer.Write("}\n");
}
```

相同的 `default_value` 替换机制也已接入 C++ 生成器（`system/tools/sysprop/CppGen.cpp`）和 Rust 生成器（`system/tools/sysprop/RustGen.cpp`），并通过 `system/tools/sysprop/Common.cpp` 中的 `SetDefaultValues()` 填充。最终效果：一个声明了 `default_value: "true"` 的属性会暴露一个当未设置时直接返回 `true` 的 getter，消除了每个调用者的 `orElse(...)` 样板代码——这些样板代码在 6.6.5 节没有默认值的属性的示例中仍然出现。这与 `legacy_prop_name`（6.6.2 节）相配合：一个重命名的属性可以先回退到其旧键，如果仍失败，再回退到声明的默认值，所有这些都在生成的访问器内部完成。
## 6.7 供应商属性与 Treble 隔离

### 6.7.1 供应商接口与属性命名空间

安卓的 Project Treble 引入了系统分区与供应商分区之间的严格分离。对于系统属性而言，这意味着：

1. **供应商属性应使用 `vendor.` 或 `persist.vendor.` 前缀。** 这可以确保它们明确位于供应商命名空间中。

2. **系统组件不应依赖供应商特定属性。** `sysprop_library` 的所有权模型在构建时会强制实施这一规则。

3. **供应商代码可见的平台属性必须保持稳定。** 当 `Platform` 拥有的 `sysprop_library` 被供应商代码使用时，只有 `Public` 作用域的属性可被访问，并且它们必须通过 API 兼容性检查。

### 6.7.2 供应商属性上下文

供应商分区在 `/vendor/etc/selinux/vendor_property_contexts` 下提供自己的 property_contexts 文件。该文件定义了供应商特定属性的 SELinux 标签。

当从供应商分区文件加载属性时，属性服务会使用一个特殊的供应商上下文：

```c++
vendor_property_contexts_.Load("/vendor/etc/selinux/vendor_property_contexts",
                              /*system_default=*/false);
```

这意味着从供应商分区文件加载的属性会以供应商 SELinux 上下文进行设置，该上下文与平台（init）上下文具有不同的访问规则。

### 6.7.3 供应商 API 级别

`ro.vendor.api_level` 属性由 init 自动计算，以反映供应商分区必须支持的最低 API 级别：

```c++
bool is_frozen_chipset = is_fcm_ro_receiver &&
    property_find("ro.board.first_api_level");
if (!is_frozen_chipset) {
    board_api_level = __ANDROID_VENDOR_API_MAX__;
}
auto api_level = std::min(AVendorSupport_getVendorApiLevelOf(...),
                          board_api_level);
```

`is_frozen_chipset` 标志是关键细微之处：声明了 `ro.board.first_api_level` 的芯片组具有冻结的供应商镜像，因此 init 可能会将 `ro.vendor.api_level` 固定到该板卡的 API 级别。而非冻结芯片组则使用 `__ANDROID_VENDOR_API_MAX__` 作为板卡贡献值，最终值是该值与通过 `AVendorSupport_getVendorApiLevelOf()` 从产品/SDK 侧得出的 API 级别中的较小者。

### 6.7.4 跨分区属性访问规则

`sysprop_library` 构建系统根据所有权和安装分区强制实施访问规则：

```mermaid
flowchart TD
    subgraph Platform
        P[Platform-owned sysprop]
    end
    subgraph Vendor
        V[Vendor-owned sysprop]
    end
    subgraph ODM
        O[ODM-owned sysprop]
    end
    subgraph Product
        Pr[Product partition]
    end
    P -->|Public scope| V
    P -->|Public scope| O
    P -->|Public scope| Pr
    V -->|Internal only| Vendor
    O -->|Internal only| ODM
    Pr -.->|Always Public scope| Platform
```

关键规则：

- **平台拥有的**属性可使用 `Public` 作用域被所有分区读取。
- **供应商拥有的**属性不能从系统分区访问。
- **ODM 拥有的**属性只能从供应商/ODM 分区访问。
- **Product（产品）**分区始终使用 `Public` 作用域，因为它不能拥有属性。

### 6.7.5 ODM 与供应商 DLKM 分区

ODM（原始设计制造商）和 DLKM（可动态加载的内核模块）分区拥有各自的 build.prop 文件，由属性服务加载。加载顺序确保 ODM 属性会覆盖供应商属性：

```c++
auto override = std::make_shared<PropertyInfos>(odm_properties);
auto source = std::make_shared<PropertyInfos>(vendor_dlkm_properties);
source->Append(std::move(override));
```

这种层级结构允许 ODM 在不修改供应商分区的情况下自定义供应商属性。
## 6.8 启动属性（Boot Properties）

### 6.8.1 编译属性（Build Properties，ro.build.*）

编译属性由编译系统在编译时设置，并嵌入在 `build.prop` 文件中。它们描述编译配置：

| 属性 | 描述 | 示例 |
|----------|-------------|---------|
| `ro.build.display.id` | 编译的显示字符串 | `UP1A.231005.007` |
| `ro.build.version.incremental` | 增量编译编号 | `10817346` |
| `ro.build.version.sdk` | SDK API 级别 | `34` |
| `ro.build.version.release` | 用户可见版本 | `14` |
| `ro.build.version.security_patch` | 安全补丁日期 | `2023-10-05` |
| `ro.build.type` | 编译类型 | `user` / `userdebug` / `eng` |
| `ro.build.tags` | 编译标签 | `release-keys` / `dev-keys` |
| `ro.build.fingerprint` | 组合指纹 | (派生得出) |
| `ro.build.id` | 编译 ID | `UP1A.231005.007` |

### 6.8.2 编译指纹派生（Build Fingerprint Derivation）

如果未显式设置，编译指纹会自动派生：

```c
// Source: system/core/init/property_service.cpp
static void property_derive_build_fingerprint() {
    std::string build_fingerprint = GetProperty("ro.build.fingerprint", "");
    if (!build_fingerprint.empty()) {
        return;  // Already set explicitly
    }

    const std::string UNKNOWN = "unknown";
    build_fingerprint = GetProperty("ro.product.brand", UNKNOWN);
    build_fingerprint += '/';
    build_fingerprint += GetProperty("ro.product.name", UNKNOWN);

    // 16KB page size device option support
    bool has16KbDevOption =
        android::base::GetBoolProperty("ro.product.build.16k_page.enabled", false);
    if (has16KbDevOption && getpagesize() == 16384) {
        build_fingerprint += "_16kb";
    }

    build_fingerprint += '/';
    build_fingerprint += GetProperty("ro.product.device", UNKNOWN);
    build_fingerprint += ':';
    build_fingerprint += GetProperty("ro.build.version.release_or_codename", UNKNOWN);
    build_fingerprint += '/';
    build_fingerprint += GetProperty("ro.build.id", UNKNOWN);
    build_fingerprint += '/';
    build_fingerprint += GetProperty("ro.build.version.incremental", UNKNOWN);
    build_fingerprint += ':';
    build_fingerprint += GetProperty("ro.build.type", UNKNOWN);
    build_fingerprint += '/';
    build_fingerprint += GetProperty("ro.build.tags", UNKNOWN);

    PropertySetNoSocket("ro.build.fingerprint", build_fingerprint, &error);
}
```

最终生成的指纹类似：
`google/raven/raven:14/UP1A.231005.007/10817346:userdebug/dev-keys`

### 6.8.3 产品属性（Product Properties，ro.product.*）

产品属性描述设备标识。它们遵循一套分区专有派生体系：每个分区可以定义自己的值，并由优先级顺序决定最终生效的值：

```c
// Source: system/core/init/property_service.cpp
static void property_initialize_ro_product_props() {
    const char* RO_PRODUCT_PROPS[] = {
        "brand", "device", "manufacturer", "model", "name",
    };
    const char* RO_PRODUCT_PROPS_DEFAULT_SOURCE_ORDER =
        "product,odm,vendor,system_ext,system";

    std::string ro_product_props_source_order =
        GetProperty("ro.product.property_source_order", "");
    if (ro_product_props_source_order.empty()) {
        ro_product_props_source_order = RO_PRODUCT_PROPS_DEFAULT_SOURCE_ORDER;
    }

    for (const auto& ro_product_prop : RO_PRODUCT_PROPS) {
        std::string base_prop = "ro.product." + std::string(ro_product_prop);
        if (!GetProperty(base_prop, "").empty()) continue;

        for (const auto& source : Split(ro_product_props_source_order, ",")) {
            std::string target_prop = "ro.product." + source + "." + ro_product_prop;
            std::string target_prop_val = GetProperty(target_prop, "");
            if (!target_prop_val.empty()) {
                PropertySetNoSocket(base_prop, target_prop_val, &error);
                break;
            }
        }
    }
}
```

`ro.product.model` 的派生链：

```mermaid
graph LR
    A["ro.product.product.model<br/>(product partition)"] -->|"highest priority"| RESULT["ro.product.model"]
    B["ro.product.odm.model<br/>(odm partition)"] -->|"if product empty"| RESULT
    C["ro.product.vendor.model<br/>(vendor partition)"] -->|"if odm empty"| RESULT
    D["ro.product.system_ext.model<br/>(system_ext partition)"] -->|"if vendor empty"| RESULT
    E["ro.product.system.model<br/>(system partition)"] -->|"lowest priority"| RESULT

    style RESULT fill:#00b894,color:#fff
```

### 6.8.4 硬件属性（Hardware Properties，ro.hardware.*）

硬件属性描述物理硬件平台：

| 属性 | 来源 | 描述 |
|----------|--------|-------------|
| `ro.hardware` | 内核命令行 / DT | 硬件平台名称 |
| `ro.boot.hardware` | 内核命令行 | 启动硬件标识符 |
| `ro.hardware.chipname` | 供应商 build.prop | SoC 芯片名称 |
| `ro.boot.hardware.cpu.pagesize` | 启动时派生 | CPU 页面大小 |

硬件属性通常来自内核命令行，然后被传播：

```c
// From ExportKernelBootProps():
{ "ro.boot.hardware", "ro.hardware", "unknown" }
```

CPU 页面大小属性是自动派生的：

```c
// Source: system/core/init/property_service.cpp
void PropertyLoadDerivedDefaults() {
    const char* PAGE_PROP = "ro.boot.hardware.cpu.pagesize";
    if (GetProperty(PAGE_PROP, "").empty()) {
        PropertySetNoSocket(PAGE_PROP, std::to_string(getpagesize()), &error);
    }
}
```

### 6.8.5 启动模式属性（Boot Mode Properties，ro.boot.*）

这些属性来自内核命令行（`androidboot.*`）和启动配置（bootconfig）：

| 属性 | 描述 |
|----------|-------------|
| `ro.boot.serialno` | 设备序列号 |
| `ro.boot.mode` | 启动模式（正常、充电、恢复） |
| `ro.boot.baseband` | 基带版本 |
| `ro.boot.bootloader` | 引导加载程序版本 |
| `ro.boot.hardware` | 硬件标识符 |
| `ro.boot.revision` | 硬件修订版 |
| `ro.boot.slot_suffix` | A/B 槽位后缀（_a 或 _b） |
| `ro.boot.verifiedbootstate` | 验证启动状态（green/yellow/orange） |

内核命令行到属性的映射：

```
Kernel cmdline:  androidboot.serialno=ABC123
    -> Property:  ro.boot.serialno=ABC123

Bootconfig:      androidboot.hardware=tensor
    -> Property:  ro.boot.hardware=tensor
```

### 6.8.6 CPU ABI 列表属性

CPU ABI 列表属性决定设备支持的指令集架构：

```c
// Source: system/core/init/property_service.cpp
static void property_initialize_ro_cpu_abilist() {
    const char* kAbilistSources[] = {
        "product", "odm", "vendor", "system",
    };

    // Find first source defining these properties
    for (const auto& source : kAbilistSources) {
        const auto abilist32_prop = "ro." + source + ".product.cpu.abilist32";
        const auto abilist64_prop = "ro." + source + ".product.cpu.abilist64";
        abilist32_prop_val = GetProperty(abilist32_prop, "");
        abilist64_prop_val = GetProperty(abilist64_prop, "");
        if (abilist32_prop_val != "" || abilist64_prop_val != "") {
            break;
        }
    }

    // Merge: 64-bit first, then 32-bit
    auto abilist_prop_val = abilist64_prop_val;
    if (abilist32_prop_val != "") {
        if (abilist_prop_val != "") abilist_prop_val += ",";
        abilist_prop_val += abilist32_prop_val;
    }

    PropertySetNoSocket("ro.product.cpu.abilist", abilist_prop_val, &error);
    PropertySetNoSocket("ro.product.cpu.abilist32", abilist32_prop_val, &error);
    PropertySetNoSocket("ro.product.cpu.abilist64", abilist64_prop_val, &error);
}
```

典型值：

- `ro.product.cpu.abilist` = `arm64-v8a,armeabi-v7a,armeabi`
- `ro.product.cpu.abilist64` = `arm64-v8a`
- `ro.product.cpu.abilist32` = `armeabi-v7a,armeabi`

### 6.8.7 完整的启动属性加载时间线

```mermaid
sequenceDiagram
    participant KER as Kernel
    participant IN1 as init (1st stage)
    participant IN2 as init (2nd stage)
    participant PS as PropertyService
    participant DATA as /data partition

    Note over KER: Boot begins
    KER->>IN1: exec /init (PID 1)
    IN1->>IN2: exec 2nd stage init

    Note over IN2: PropertyInit()
    IN2->>IN2: mkdir /dev/__properties__
    IN2->>IN2: CreateSerializedPropertyInfo()
    IN2->>IN2: __system_property_area_init()

    Note over IN2: Load kernel properties
    IN2->>IN2: ProcessKernelDt() -> ro.boot.*
    IN2->>IN2: ProcessBootconfig() -> ro.boot.*
    IN2->>IN2: ProcessKernelCmdline() -> ro.boot.*
    IN2->>IN2: ExportKernelBootProps() -> ro.serialno, ro.hardware, ...

    Note over IN2: Load partition properties
    IN2->>IN2: /system/build.prop
    IN2->>IN2: /system_ext/etc/build.prop
    IN2->>IN2: /vendor/build.prop
    IN2->>IN2: /odm/etc/build.prop
    IN2->>IN2: /product/etc/build.prop

    Note over IN2: Derive computed properties
    IN2->>IN2: property_initialize_ro_product_props()
    IN2->>IN2: property_derive_build_fingerprint()
    IN2->>IN2: property_initialize_ro_cpu_abilist()
    IN2->>IN2: property_initialize_ro_vendor_api_level()

    Note over PS: StartPropertyService()
    IN2->>PS: Create property_service sockets
    PS->>PS: Start epoll threads

    Note over DATA: /data mounted
    IN2->>PS: kLoadPersistentProperties
    PS->>DATA: LoadPersistentProperties()
    DATA-->>PS: persist.* properties
    PS->>PS: InitPropertySet("ro.persistent_properties.ready", "true")

    Note over PS: System fully booted
    PS->>PS: sys.boot_completed = 1
```

---
## 6.9 Android 17 属性变更

属性机制已十分成熟，因此 Android 17 的改动更多是打磨而非重新设计。它们集中在两个领域：init/SELinux 写入路径和 Soong `sysprop_library` 构建机制。本节将前文已融入上下文的差异点汇总在一起，并标注其来源，使本章同时可作为从 16 到 17 的升级清单。

### 6.9.1 sysprop_library 移除 API 文本文件检查

最重大的变更移除了 `sysprop_library` 的 API 快照文件。在 Android 17 之前，每个模块都会检入 `api/<name>-current.txt` 和 `api/<name>-latest.txt`，Soong 会在每次构建时从 `.sysprop` 源文件中导出 API 并与这两个文件进行比较。Android 17 从 `system/libsysprop` 中删除了这些文件（树中已无残留），并从 `build/soong/sysprop/sysprop_library.go` 中剥离了导出与比较逻辑；该模块的 `GenerateAndroidBuildActions()` 现在仅验证源文件扩展名。一个 sysprop 库暴露的稳定接口由每个属性的 `scope` 和跨分区 `property_owner` 规则管控，而不再依赖检入的 API 文件。第 6.6.8 节详细介绍了新的代码路径。

### 6.9.2 .sysprop 模式中的默认值和旧版名称

`system/tools/sysprop/sysprop.proto` 中的 `.sysprop` 模式新增了 `default_value` 字段（字段编号 10）。当设置该字段后，生成的 Java/C++/Rust getter 会返回一个具体值而非 `Optional`，并在属性未设置时代入声明的默认值，从而省去每个调用方的 `orElse(...)` 样板代码。与之配套的是 `legacy_prop_name`（字段编号 9），它允许一个已重命名的属性回退到旧的键名。两者都由 `JavaGen.cpp`、`CppGen.cpp` 和 `RustGen.cpp` 生成，并由 `system/tools/sysprop/Common.cpp` 中的 `SetDefaultValues()` 注入默认值。第 6.6.10 节展示了生成的代码。

### 6.9.3 写入时信息更丰富的 SELinux 拒绝记录

`system/core/init/property_service.cpp` 中的 `CheckPermissions()` 现在会在 `property_service { set }` 检查失败时，在返回的错误字符串中嵌入源和目标 SELinux 上下文（“init: enhance SELinux denial error message for set property service”）。由于内核的 AVC 拒绝日志可能因审计限速而被丢弃，让 init 自行报告 `source_context=...` / `target_context=...` 使得属性设置失败更容易定位。同一函数也通过 `CheckControlPropertyPerms()` 显式处理 `ctl.` 权限，该函数同时检查旧式 `ctl.<service>` 和新式 `ctl.<action>$<service>` 形式。第 6.3.3 和 6.3.5 节介绍了写入路径的检查。

### 6.9.4 加载文件时的属性展开，以及冻结芯片的 api_level

两个较小的 init 改良完善了整体改动。首先，`load_properties_from_file()` 现在会对从文件读取的 `import` 文件名和属性值都执行 `ExpandProps()`，因此 `build.prop` 中的 `${ro.foo}` 式引用会在文件加载时被解析：

```c
// Source: system/core/init/property_service.cpp, load_properties_from_file()
auto expanded_value = ExpandProps(value);
```

其次，`property_initialize_ro_vendor_api_level()` 加入了第 6.7.3 节描述的 `is_frozen_chipset` 逻辑：声明了 `ro.board.first_api_level` 的芯片被视为已冻结，并可将 `ro.vendor.api_level` 降低至板的 API 等级，而不再始终贡献 `__ANDROID_VENDOR_API_MAX__`。

### 6.9.5 aconfig 与 sysprop：何时使用哪个

Android 17 时期一个反复出现的问题是：何时该使用系统属性（system property），何时该使用 aconfig 标志（aconfig flag）（第 3 章）。它们解决不同的问题，对于新代码而言边界很重要：

- **System properties / `sysprop_library`** 是一个运行时、设备全局的键值存储。值可以在运行时读取和（对于可变命名空间）写入，可以跨重启持久化（`persist.*`），可由引导加载程序设置（`ro.boot.*`），并按 SELinux 上下文和 Treble 所有权进行分区。将它们用于设备配置、构建标识、运行时状态以及厂商/HAL 可调参数——即那些因设备或因启动而异的内容。
- **aconfig flags** 是构建时声明的功能标志，带有生成的、类型化的访问器和发布版本滚动模型。它们控制某个代码路径在特定构建中是否*编译并启用*，并通过生成的 `*_flags` 库读取，而不通过 `SystemProperties`。将它们用于将某项功能置于标志之后并按计划逐步开启。

实践中，`sysprop_library` 回答的是“此设备当前被配置要做什么”，而 aconfig 回答的是“此功能在此构建中是否已开启”。Android 17 继续将一次性布尔型 `ro.*`/`persist.*` 调试开关迁移到 aconfig，以实现功能门控，同时将真正的设备配置保留在属性存储上。两者是互补关系，而非互相替代。
## 6.10 Rust 系统属性 API：librustutils

Java `SystemProperties` 类（第 6.5 节）和 bionic C 入口点（第 6.1 节）并不是属性存储（property store）仅有的“一等公民”客户端。Android 现在包含越来越多用 Rust 编写的平台组件——keystore2、Rust zygote、init 的部分模块、KeyMint HAL、eBPF 加载器——这些组件不直接链接 bionic 的 C API。它们通过一个位于 `system/librustutils/` 目录下的小型 Rust 库（crate）——`librustutils`——来读取、写入和监听属性。这个库是本章介绍的 C 和 Java API 在 Rust 侧的补充，值得深入理解，因为它是 Rust 平台代码访问属性存储的**唯一**方式。

### 6.10.1 这个 Crate 是什么

`librustutils` 是一个大约 1750 行的 Rust crate，它为少量 bionic 设施提供了安全封装（safe wrapper）；如果没有这些封装，Rust 组件就只能通过原始的 FFI（外部函数接口）来调用它们。其模块映射在 `system/librustutils/rustutils/src/lib.rs` 和 `system/librustutils/rustutils/src/android.rs` 中声明：

- `system_properties`——基于 bionic 系统属性的安全读取/设置/等待操作，外加一个 `PropertyWatcher` 类型。这是本章关注的部分。
- `sockets`——`android_get_control_socket()`，返回一个代表 init 所创建并命名的 Unix 域套接字的 `OwnedFd`（第 4 章的套接字传递机制）。
- `inherited_fd`——为跨 `exec` 继承的文件描述符提供安全的 `OwnedFd` 所有权管理。
- 更小的辅助模块：`process`、`rootdev`、`users` 以及 `log` 模块。

该 crate 在 `system/librustutils/rustutils/Android.bp` 中被构建为 `librustutils`。系统属性模块通过一个自动生成的 bindgen 封装 `libsystem_properties_bindgen` 来对接 bionic，该封装的允许列表（在同一个 `Android.bp` 文件中）精确固定了该 crate 所需的五个 bionic 符号：`__system_property_find`、`__system_property_foreach`、`__system_property_read_callback`、`__system_property_set` 和 `__system_property_wait`。下面的每一次调用，在安全的 Rust 外观之下，都是这些 bionic 调用之一——即本章前面描述的共享内存读取路径和属性服务写入路径，并没有增加任何新的 IPC 机制。

### 6.10.2 读取、写入与遍历

`system/librustutils/rustutils/src/android/system_properties.rs` 中的自由函数覆盖了常见场景，调用者完全无需接触指针：

```rust
```rust
// Source: system/librustutils/rustutils/src/android/system_properties.rs

/// Reads a system property. Returns Ok(None) if the property doesn't exist.
pub fn read(name: &str) -> Result<Option<String>>;

/// Returns the property's value as a bool ("1"/"y"/"yes"/"on"/"true" ->
/// true, "0"/"n"/"no"/"off"/"false" -> false), or default_value otherwise.
pub fn read_bool(name: &str, default_value: bool) -> Result<bool>;

/// Writes a system property (wraps __system_property_set).
pub fn write(name: &str, value: &str) -> Result<()>;

/// Iterates the properties the current process is allowed to access.
pub fn foreach<F>(mut f: F) -> Result<()> where F: FnMut(&str, &str);
```
```

`read()` 和 `read_bool()` 反映了与 Java `getBoolean()`（第 6.5.2 节）接受的相同的布尔解析词汇。当 `__system_property_set` 返回 `-1` 时，`write()` 返回 `PropertyWatcherError::SetPropertyFailed`，Rust 调用者通过这种方式观察到 SELinux 拒绝或属性服务上报的单次写入违规（第 6.3.3 节）。如果属性区域尚未建立，`foreach()` 会返回 `PropertyWatcherError::Uninitialized`。

错误被定义为一个带类型的枚举 `PropertyWatcherError`，位于 `system/librustutils/rustutils/src/android/system_properties/error.rs`，包含以下变体：属性缺失、区域未初始化、等待超时、名称或值中包含空字节、以及非 UTF-8 的值——这样 C API 中一个赤裸的 `-1` 便成为可匹配的 Rust 值。

### 6.10.3 PropertyWatcher：监听变化

最具特色的类型是 `PropertyWatcher`。C API 暴露了 `__system_property_wait`，它会阻塞在一个 futex 上，直到某个属性的序列号发生变化（第 6.1.6 节的无等待协议就是推动该序列号更新的机制）。`PropertyWatcher` 将这一循环封装在一个安全、可追踪序列号的对象中，这样 Rust 代码就能无竞态地等待某个属性出现、改变或达到特定值：

```rust
```rust
// Source: system/librustutils/rustutils/src/android/system_properties.rs
pub struct PropertyWatcher {
    prop_name: CString,
    prop_info: Option<&'static PropInfo>,
    serial: c_uint,
}

impl PropertyWatcher {
    pub fn new(name: &str) -> Result<Self>;
    // Read current name/value via __system_property_read_callback.
    pub fn read<T, F>(&mut self, f: F) -> Result<T> where F: FnMut(&str, &str) -> T;
    pub fn read_string(&mut self) -> Result<Option<String>>;
    // Block until the property changes, or the timeout elapses.
    pub fn wait(&mut self, timeout: Option<Duration>) -> Result<()>;
    // Block until the property exists and equals expected_value.
    pub fn wait_for_value(&mut self, expected_value: &str,
                          timeout: Option<Duration>) -> Result<()>;
}
```
```

内部实现上，`wait()` 会记录上次观察到的变化的序列号，并将其传回 `__system_property_wait`，因此两次等待之间发生的变化不会被遗漏。如果被监听的属性尚不存在，观察者会先等待**全局**序列号（传入空的 `prop_info` 指针），直到该属性被创建，然后再切换到监听该属性自身的序列号。这也是 keystore2 阻塞等待引导里程碑的精确方式——例如在 `system/security/keystore2/src/globals.rs` 和 `system/security/keystore2/src/super_key.rs` 中对 `PropertyWatcher::new("sys.boot_completed")` 以及 `keystore.boot_level` 的观察。

### 6.10.4 它的定位与使用者

有两点使 `librustutils` 成为本章前面介绍的那些 API 的天然 Rust 对应物。第一，它被广泛依赖：整个源码树中约有 87 个构建模块在其 `Android.bp` 中列出了 `librustutils`，包括 `system/security/keystore2/Android.bp`、Rust zygote（`system/zygote/zygote/Android.bp`）、KeyMint HAL（`system/keymint/hal/Android.bp`）以及 eBPF 加载器（`system/bpf/loader/Android.bp`）。第二，它是 Soong 构建系统中 `sysprop_library` 生成器针对 Rust 的目标运行时。`system/librustutils/rustutils/src/android/system_properties/parsers_formatters.rs` 中的 `parsers_formatters` 模块被文档标注为“只应当用于系统属性生成的代码”，而该 crate 的 `error.rs` 中的 `SysPropError` 枚举正是生成的 Rust 访问器（accessor）所返回的错误类型——这条生成路径与第 6.6 节描述的基于 `.sysprop` 驱动的 `RustGen.cpp` 相同。因此，在 Rust 中使用带类型的 `sysprop_library` 访问器时，最终也是通过这个 crate 进行读取和写入，就像 Java 访问器通过 `android.os.SystemProperties` 进行操作一样。

关键要点：当平台上的 Rust 组件需要一个属性时，它并不会重新实现套接字协议或共享内存读取。它只需调用 `rustutils::system_properties::{read, write, read_bool, foreach}` 或构造一个 `PropertyWatcher`，而该 crate 会将这些调用向下传递到与 C 和 Java API 所使用的完全相同的 bionic 原语和属性服务路径。
## 6.11 动手试试：探索系统属性

本节提供一系列动手练习，帮助理解系统属性机制。所有练习假设您有一个通过 `adb` 连接的设备或模拟器，并运行 `userdebug` 或 `eng` 构建。

### 6.11.1 练习：列出与检查属性

**列出所有属性：**

```bash
# List all properties (typically 800-1200 on a real device)
adb shell getprop | wc -l

# List all read-only properties
adb shell getprop | grep "^\[ro\."

# List all persistent properties
adb shell getprop | grep "^\[persist\."
```

**读取特定属性：**

```bash
# Build fingerprint
adb shell getprop ro.build.fingerprint

# Device model
adb shell getprop ro.product.model

# API level
adb shell getprop ro.build.version.sdk

# Boot mode
adb shell getprop ro.bootmode

# Check if device is debuggable
adb shell getprop ro.debuggable
```

**检查属性区域文件（property area files）：**

```bash
# List the property area files
adb shell ls -la /dev/__properties__/

# Check the property_info file size
adb shell ls -la /dev/__properties__/property_info

# Count property area files (one per SELinux context)
adb shell ls /dev/__properties__/ | wc -l
```

### 6.11.2 练习：设置与观察属性

**设置一个调试属性：**

```bash
# Set a debug property (allowed for shell user on userdebug builds)
adb shell setprop debug.mytest.value "hello world"

# Verify it was set
adb shell getprop debug.mytest.value
# Output: hello world

# Try setting a persist property
adb shell setprop persist.mytest.value "survives reboot"
adb shell getprop persist.mytest.value

# Reboot and verify persistence
adb reboot
# After reboot:
adb shell getprop persist.mytest.value
# Output: survives reboot
```

**观察只读约束：**

```bash
# Try to change a read-only property (will fail)
adb shell setprop ro.build.type "eng"
# This will silently fail or produce an error

# Verify it didn't change
adb shell getprop ro.build.type
```

### 6.11.3 练习：监听属性变化

**使用 waitforprop 等待属性：**

```bash
# In one terminal, wait for a property to change
adb shell "
    echo 'Waiting for debug.mytest.signal...'
    while [ \"\$(getprop debug.mytest.signal)\" != 'go' ]; do
        sleep 0.1
    done
    echo 'Signal received!'
"

# In another terminal, trigger the change
adb shell setprop debug.mytest.signal go
```

**使用 watchprops 监听所有属性变化：**

```bash
# Start watching (this tool blocks and prints changes as they happen)
adb shell watchprops
# Now set any property in another terminal to see it reported
```

### 6.11.4 练习：检查属性上下文

**查看 property_contexts 文件：**

```bash
# Platform property contexts
adb shell cat /system/etc/selinux/plat_property_contexts | head -30

# Vendor property contexts
adb shell cat /vendor/etc/selinux/vendor_property_contexts | head -20

# Check what context a specific property has
adb shell getprop -Z debug.test.value
```

**测试 SELinux 强制访问控制：**

```bash
# Check what your shell's SELinux context is
adb shell id -Z

# Try to set a property you shouldn't have access to
adb shell setprop ro.boot.serialno "fake"
# This should fail due to both read-only and SELinux restrictions

# Check the audit log for denials
adb shell dmesg | grep "avc.*property_service"
```

### 6.11.5 练习：持久化属性存储

**检查持久化属性文件：**

```bash
# Check the persistent properties file
adb shell ls -la /data/property/

# The file is protobuf-encoded, so it's not directly human-readable
# You can examine it with a hex dump
adb shell xxd /data/property/persistent_properties | head -20
```

**跟踪持久化属性的写入：**

```bash
# Set a persistent property and observe the file update
adb shell "
    ls -la /data/property/persistent_properties
    setprop persist.mytest.timestamp \$(date +%s)
    ls -la /data/property/persistent_properties
"
# The file size and modification time should change
```

### 6.11.6 练习：属性推导链

**追踪产品属性推导：**

```bash
# See where ro.product.model comes from
# Check each source partition:
echo "System:     $(adb shell getprop ro.product.system.model)"
echo "System_ext: $(adb shell getprop ro.product.system_ext.model)"
echo "Vendor:     $(adb shell getprop ro.product.vendor.model)"
echo "ODM:        $(adb shell getprop ro.product.odm.model)"
echo "Product:    $(adb shell getprop ro.product.product.model)"
echo ""
echo "Final:      $(adb shell getprop ro.product.model)"
echo "Source order: $(adb shell getprop ro.product.property_source_order)"
```

**检查构建指纹组件：**

```bash
echo "Brand:   $(adb shell getprop ro.product.brand)"
echo "Name:    $(adb shell getprop ro.product.name)"
echo "Device:  $(adb shell getprop ro.product.device)"
echo "Release: $(adb shell getprop ro.build.version.release_or_codename)"
echo "ID:      $(adb shell getprop ro.build.id)"
echo "Incr:    $(adb shell getprop ro.build.version.incremental)"
echo "Type:    $(adb shell getprop ro.build.type)"
echo "Tags:    $(adb shell getprop ro.build.tags)"
echo ""
echo "Fingerprint: $(adb shell getprop ro.build.fingerprint)"
```

### 6.11.7 练习：通过属性控制服务

**使用 ctl.* 属性控制服务：**

```bash
# List running services
adb shell getprop | grep "init.svc\." | grep running

# Check a specific service state
adb shell getprop init.svc.adbd

# Restart a service via ctl property (requires appropriate permissions)
adb root
adb shell setprop ctl.restart adbd

# Watch the service state change
adb shell "
    echo 'Before: '$(getprop init.svc.adbd)
    setprop ctl.restart adbd
    sleep 1
    echo 'After:  '$(getprop init.svc.adbd)
"
```

### 6.11.8 练习：构建 sysprop 库

**创建一个最小的 sysprop_library：**

创建一个 `.sysprop` 文件：

```protobuf
# my_module/MyAppProperties.sysprop
module: "com.example.MyAppProperties"
owner: Platform

prop {
    api_name: "debug_enabled"
    type: Boolean
    scope: Internal
    access: ReadWrite
    prop_name: "persist.myapp.debug_enabled"
}

prop {
    api_name: "max_connections"
    type: Integer
    scope: Internal
    access: ReadWrite
    prop_name: "persist.myapp.max_connections"
}
```

创建 `Android.bp`：

```json
sysprop_library {
    name: "MyAppProperties",
    srcs: ["MyAppProperties.sysprop"],
    property_owner: "Platform",
}
```

构建后，生成的库提供类型安全的访问：

```java
// Generated Java usage
import com.example.MyAppProperties;

// Type-safe boolean getter (returns Optional<Boolean>)
Optional<Boolean> debug = MyAppProperties.debug_enabled();
if (debug.orElse(false)) {
    Log.d(TAG, "Debug mode is enabled");
}

// Type-safe integer getter
Optional<Integer> maxConn = MyAppProperties.max_connections();
int connections = maxConn.orElse(10);

// Type-safe setters
MyAppProperties.debug_enabled(true);
MyAppProperties.max_connections(20);
```

### 6.11.9 练习：衡量属性读取性能

**基准测试属性读取：**

```bash
# Time 10000 property reads
adb shell "
    START=\$(date +%s%N)
    for i in \$(seq 1 10000); do
        getprop ro.build.fingerprint > /dev/null
    done
    END=\$(date +%s%N)
    ELAPSED=\$(( (END - START) / 1000000 ))
    echo \"10000 reads in \${ELAPSED}ms\"
    echo \"Average: \$(( ELAPSED * 1000 / 10000 )) us per read\"
"
```

注意 `getprop` 涉及进程创建开销。实际的共享内存查找要快得多（通常低于 1 微秒）。更准确的基准测试会使用原生程序，直接调用 `__system_property_find()` 和 `__system_property_read_callback()`。

### 6.11.10 练习：探索内存中的属性 Trie 树

**使用 debuggerd 检查属性内存映射：**

```bash
# Find the init process
adb shell "cat /proc/1/maps | grep __properties__"
# This shows the memory-mapped property regions for init

# For any other process, replace 1 with the PID:
PID=$(adb shell pidof com.android.systemui)
adb shell "cat /proc/$PID/maps | grep __properties__"
```

本练习揭示了每个进程都将属性区域映射到可能不同的虚拟地址，但它们都通过共享内存映射文件引用相同的物理页。

---
## 概述

Android 的系统属性（System Properties）是一种看似简单的机制，但其键值对接口之下隐藏着相当复杂的实现。该架构通过多个相互协作的子系统来达成设计目标：

1. **无锁读取（Lock-free reads）**：通过内存映射文件（memory-mapped files）结合基于前缀树（trie）的查找结构实现，采用原子操作（atomic operations）和脏备份区域协议（dirty-backup-area protocol），确保无需锁即可保证一致性。

2. **集中化写入（Centralized writes）**：通过 init 的属性服务（property service）实现，该服务通过 Unix 域套接字（Unix domain sockets）接受请求，并协调对共享内存的所有变更。

3. **SELinux 强制访问控制（SELinux enforcement）**：通过基于上下文（per-context）的属性区域文件实现，每个 SELinux 上下文拥有自己的内存映射文件，并受到内核强制访问控制的保护。

4. **类型化属性（Typed properties）**：通过 `sysprop_library` 构建系统模块实现，该模块可生成 Java、C++ 和 Rust 的类型安全访问器（type-safe accessors）。在 Android 17 中，移除了旧有的已提交 API 文本文件兼容性检查，且 `.sysprop` 模式新增了 `default_value` 和 `legacy_prop_name` 字段，这些字段会被生成器内置到访问器中。

5. **分区隔离（Partition isolation）**：通过遵循 Treble 对齐的所有权模型实现，其中平台（platform）、厂商（vendor）和 ODM 属性拥有明确定义的边界与访问规则。init 在推导 `ro.vendor.api_level` 时会考虑芯片固化（frozen-chipset）的情况。

系统属性相关的关键源文件如下：

| 组件 | 路径 |
|-----------|------|
| 属性服务 (init) | `system/core/init/property_service.cpp` |
| 持久化属性 | `system/core/init/persistent_properties.cpp` |
| 共享内存前缀树 | `bionic/libc/system_properties/prop_area.cpp` |
| prop_info 结构体 | `bionic/libc/system_properties/include/system_properties/prop_info.h` |
| 前缀树节点结构体 | `bionic/libc/system_properties/include/system_properties/prop_area.h` |
| 系统属性核心 | `bionic/libc/system_properties/system_properties.cpp` |
| NDK API | `bionic/libc/bionic/system_property_api.cpp` |
| 序列化上下文 | `bionic/libc/system_properties/contexts_serialized.cpp` |
| 属性信息前缀树 | `system/core/property_service/libpropertyinfoparser/include/property_info_parser/property_info_parser.h` |
| Java API | `frameworks/base/core/java/android/os/SystemProperties.java` |
| Soong sysprop_library | `build/soong/sysprop/sysprop_library.go` |
| .sysprop 模式（proto） | `system/tools/sysprop/sysprop.proto` |
| sysprop Java/C++/Rust 代码生成 | `system/tools/sysprop/JavaGen.cpp`、`system/tools/sysprop/CppGen.cpp`、`system/tools/sysprop/RustGen.cpp` |
| 平台属性上下文 | `system/sepolicy/private/property_contexts` |
| .sysprop 示例文件 | `system/libsysprop/srcs/android/sysprop/BluetoothProperties.sysprop` |