# 第56章：虚拟化框架

Android 虚拟化框架（Android Virtualization Framework，AVF）为 Android 设备引入硬件支持的虚拟机，支持机密计算工作负载，即使与宿主操作系统隔离也能正常运行。AVF 基于 pKVM（protected KVM）、crosvm 和 Microdroid 构建，创建了一个完整的生态系统，用于在受保护虚拟机（protected virtual machines，pVMs）中运行受信任的代码。本章将剖析该栈的每一层——从 EL2 虚拟机监视器、虚拟机固件、基于 Rust 的虚拟机监控器、轻量级客户操作系统，到将它们整合在一起的用户空间服务架构。

---
## 56.1 Android 虚拟化框架（AVF）

### 56.1.1 概述与动机

Android 虚拟化框架提供了超越传统 Android 应用沙箱的安全且私密的执行环境。应用沙箱通过 Linux 内核提供进程级隔离，而 AVF 则通过 CPU 虚拟化扩展提供硬件强制的隔离。即使 Android 主机内核被攻破，受保护虚拟机（pVM）的内存也无法被访问。

该框架的 `packages/modules/Virtualization/README.md` 文件中标明了核心价值主张：

> Android 虚拟化框架（AVF）为执行代码提供了安全且私密的执行环境。AVF 非常适合需要比 Android 应用沙箱更强的隔离保证的安全导向用例。

AVF 针对以下几个关键用例：

1. **机密计算** —— 运行机器学习模型或敏感算法，代码和数据不得被主机观测。
2. **可信编译** —— `composd` 服务使用 AVF 在虚拟机内编译 ART 工件（artifacts），确保编译器本身未被篡改。
3. **远程密钥部署** —— RKP 虚拟机在一个由远程服务器认证的隔离环境中处理加密密钥操作。
4. **隔离服务** —— 需要对其执行环境提供强保证的第三方工作负载。

### 56.1.2 高层架构

AVF 被构建为一个分层系统，各组件之间有清晰的边界：

```mermaid
graph TB
    subgraph "Host Android"
        APP["Android App"]
        VS["VirtualizationService"]
        VM_CLI["vm CLI Tool"]
        COMPOSD["composd"]
        VIRTMGR["virtmgr"]
    end

    subgraph "Virtual Machine Monitor"
        CROSVM["crosvm (Rust VMM)"]
    end

    subgraph "Hypervisor (EL2)"
        PKVM["pKVM Hypervisor"]
    end

    subgraph "Protected VM"
        PVMFW["pVM Firmware (pvmfw)"]
        MICRODROID["Microdroid Guest OS"]
        PAYLOAD["VM Payload"]
    end

    APP -->|"Java/AIDL API"| VS
    VM_CLI -->|"Binder"| VS
    COMPOSD -->|"Binder"| VS
    VS --> VIRTMGR
    VIRTMGR --> CROSVM
    CROSVM -->|"KVM ioctls"| PKVM
    PKVM -->|"loads"| PVMFW
    PVMFW -->|"verifies & boots"| MICRODROID
    MICRODROID -->|"runs"| PAYLOAD
```

### 56.1.3 com.android.virt APEX

AVF 以 `com.android.virt` APEX 模块的形式交付，使其能够独立于主 Android 平台进行更新。该 APEX 包含：

- `vm` 命令行工具
- `VirtualizationService` 和 `virtmgr` 守护进程
- Microdroid 内核和系统镜像
- `pvmfw.bin` 固件二进制文件
- `crosvm` 二进制文件
- Java 和原生客户端库
- `composd` 编译编排守护进程

从源码安装该 APEX：

```sh
banchan com.android.virt aosp_arm64
UNBUNDLED_BUILD_SDKS_FROM_SOURCE=true m apps_only dist
adb install out/dist/com.android.virt.apex
adb reboot
```

### 56.1.4 非保护虚拟机与保护虚拟机

AVF 支持两种虚拟机模式：

| 属性 | 非保护虚拟机 | 保护虚拟机（pVM） |
|---|---|---|
| 内存隔离 | 标准 KVM 隔离 | pKVM 强制：主机无法访问客户机内存 |
| 固件 | 无 pvmfw | pvmfw 在启动前验证客户机 |
| DICE 链 | 不可用 | 从 ROM 到负载的完整 DICE 链 |
| 远程认证 | 不支持 | 通过 RKP 虚拟机支持 |
| Cuttlefish 支持 | 是 | 否（需要硬件 pKVM） |
| 调试支持 | 完整 | 有限（由调试策略控制） |

`vm info` 命令会报告设备支持哪些模式：

```
Both protected and non-protected VMs are supported.
Hypervisor version: 1.0
/dev/kvm exists.
```

根据 `packages/modules/Virtualization/android/vm/src/main.rs`，info 命令的实现查询设备能力：

```rust
fn command_info(service: &dyn IVirtualizationService) -> Result<(), Error> {
    let non_protected_vm_supported = hypervisor_props::is_vm_supported()?;
    let protected_vm_supported = hypervisor_props::is_protected_vm_supported()?;
    match (non_protected_vm_supported, protected_vm_supported) {
        (false, false) => println!("VMs are not supported."),
        (false, true) => println!("Only protected VMs are supported."),
        (true, false) => println!("Only non-protected VMs are supported."),
        (true, true) => println!("Both protected and non-protected VMs are supported."),
    }
    // ...
}
```

### 56.1.5 支持的设备

如 `packages/modules/Virtualization/docs/getting_started.md` 所述，AVF 支持：

- **Pixel 7 / 7 Pro** (`aosp_panther`, `aosp_cheetah`) —— pKVM 默认启用
- **Pixel 6 / 6 Pro** (`aosp_oriole`, `aosp_raven`) —— pKVM 需要显式启用
- **Pixel Fold** (`aosp_felix`)
- **Pixel Tablet** (`aosp_tangorpro`)
- **Cuttlefish** (`aosp_cf_x86_64_phone`) —— 仅非保护虚拟机

对于 Pixel 6 设备，pKVM 必须显式启用：

```shell
adb reboot bootloader
fastboot flashing unlock
fastboot oem pkvm enable
fastboot reboot
```

### 56.1.6 DICE 认证链

设备标识符组合引擎（DICE）提供了从设备 ROM 到每个启动阶段再到运行中的虚拟机负载的密码学信任链。每个阶段度量下一个阶段，形成一条可以证明虚拟机身份的证书链。

```mermaid
graph LR
    ROM["ROM (UDS)"] --> ABL["Android Bootloader"]
    ABL --> PVMFW["pvmfw"]
    PVMFW --> KERNEL["Microdroid Kernel"]
    KERNEL --> OS["Microdroid OS"]
    OS --> PAYLOAD["VM Payload"]

    style ROM fill:#f96,stroke:#333
    style ABL fill:#fc6,stroke:#333
    style PVMFW fill:#ff6,stroke:#333
    style KERNEL fill:#6f6,stroke:#333
    style OS fill:#6cf,stroke:#333
    style PAYLOAD fill:#96f,stroke:#333
```

正如 `packages/modules/Virtualization/docs/pvm_dice_chain.md` 中所述：

> 虚拟机 DICE 链是一组密码学链接的证书链，捕获了虚拟机整个执行环境的度量。
>
> 该链应植根于设备的 ROM，并涵盖虚拟机加载和启动过程中涉及的所有组件。

厂商从 ROM 到 ABL 构建该链，然后将其传递给 pvmfw。交接格式为 CBOR 编码。下列为这三个字段的说明性 CDDL（以下标识符是描述性的，并非源码标识符；Rust 端将其解析为 `BccHandover`，并通过 `packages/modules/Virtualization/guest/pvmfw/src/dice/chain.rs` 中的 `DiceChainInfo` / `DiceChainEntry` 遍历）：

```
DiceHandover = {
  1 : bstr .size 32,     ; CDI_Attest
  2 : bstr .size 32,     ; CDI_Seal
  3 : DiceChain,         ; Android DICE chain
}
```

CDI（复合设备标识符）值服务于两个目的：

- **CDI_Attest** —— 用于导出身份证明的认证密钥对
- **CDI_Seal** —— 用于导出加密持久数据的密封密钥

### 56.1.7 远程认证

虚拟机远程认证允许 pVM 向第三方证明其可信度。如 `packages/modules/Virtualization/docs/vm_remote_attestation.md` 所述，该机制涉及两个阶段：

1. **RKP 虚拟机认证** —— 轻量级 RKP 虚拟机针对远程 RKP 服务器进行认证，该服务器验证 DICE 链是否植根于真实设备。
2. **pVM 认证** —— 现在已受信任的 RKP 虚拟机验证客户端 pVM 的 DICE 链，确认它们在真实的虚拟机环境中运行预期的代码。

```mermaid
sequenceDiagram
    participant pVM as Protected VM
    participant RKP_VM as RKP VM
    participant RKP_Server as RKP Server

    Note over RKP_VM,RKP_Server: Phase 1: RKP VM Attestation
    RKP_VM->>RKP_Server: Submit DICE chain
    RKP_Server->>RKP_Server: Verify root public key in RKP DB
    RKP_Server->>RKP_Server: Verify RKP VM markers in chain
    RKP_Server-->>RKP_VM: Attestation certificate

    Note over pVM,RKP_VM: Phase 2: pVM Attestation
    pVM->>RKP_VM: Submit pVM DICE chain + challenge
    RKP_VM->>RKP_VM: Validate pVM chain against own chain
    RKP_VM-->>pVM: Signed attestation certificate + private key
```

成功认证的输出包含一张带有自定义 OID 扩展（`1.3.6.1.4.1.11129.2.1.29.1`）的叶子证书，该扩展描述了虚拟机负载：

```
AttestationExtension ::= SEQUENCE {
    attestationChallenge       OCTET_STRING,
    isVmSecure                 BOOLEAN,
    vmComponents               SEQUENCE OF VmComponent,
}
```

### 56.1.8 源码仓库结构

位于 `packages/modules/Virtualization/` 的 AVF 仓库组织如下：

```
packages/modules/Virtualization/
    android/
        composd/                 # Compilation orchestration service
        virtualizationservice/   # Core VirtualizationService daemon
        virtmgr/                 # VM manager (per-VM process)
        vm/                      # vm CLI tool
        MicrodroidDemoApp/       # Demo application
        VmAttestationDemoApp/    # Attestation demo
        fd_server/               # File descriptor server
    build/
        microdroid/              # Microdroid OS build files
    guest/
        pvmfw/                   # pVM Firmware
        service_vm/              # Service VM (RKP)
        kernel/                  # Microdroid kernel config
        encryptedstore/          # Encrypted storage support
    libs/
        framework-virtualization/ # Java API
        libvm_payload/            # VM Payload native API
        libvmbase/                # Common VM base library
        libvmclient/              # VM client library
        libhypervisor_backends/   # Hypervisor abstraction
    docs/                        # Documentation
    tests/                       # Test suites
```

---
## 56.2 pKVM 虚拟机监控器（pKVM Hypervisor）

### 56.2.1 架构概述

pKVM（protected KVM）是一款轻量级虚拟机监控器（hypervisor），运行于 ARM 异常级别 2（EL2）。它扩展了标准 Linux KVM，提供了即使在主机内核被攻破时依然有效的内存隔离保证。与传统虚拟机监控器不同，pKVM 旨在拥有最小的可信计算基（TCB）——它不管理设备或调度虚拟机（VM），而是专注于内存访问控制。

```mermaid
graph TB
    subgraph "EL3 (Secure Monitor)"
        TF_A["ARM Trusted Firmware"]
    end

    subgraph "EL2 (Hypervisor)"
        PKVM_CORE["pKVM Core"]
        S2PT["Stage-2 Page Tables"]
    end

    subgraph "EL1 (Host Kernel)"
        HOST_KVM["KVM Host Driver"]
        HOST_KERNEL["Linux Kernel"]
    end

    subgraph "EL1 (Guest)"
        GUEST_OS["Guest Kernel"]
    end

    subgraph "EL0 (Host User)"
        CROSVM_PROC["crosvm Process"]
    end

    subgraph "EL0 (Guest User)"
        PAYLOAD_PROC["Payload Process"]
    end

    TF_A --> PKVM_CORE
    PKVM_CORE --> S2PT
    HOST_KVM -->|"HVC calls"| PKVM_CORE
    S2PT -->|"controls"| HOST_KERNEL
    S2PT -->|"controls"| GUEST_OS
    HOST_KERNEL --> CROSVM_PROC
    GUEST_OS --> PAYLOAD_PROC
```

### 56.2.2 内存隔离模型

pKVM 的基本安全特性是保护虚拟机（protected VM）的内存对主机不可访问。这通过由 EL2 虚拟机监控器独占控制的 ARM 阶段 2（Stage-2）页表来实施：

1. **主机内存**——映射在主机的 Stage-2 页表中，从所有客户机（guest）的 Stage-2 页表中取消映射。
2. **客户机内存**——映射在客户机的 Stage-2 页表中，从主机的 Stage-2 页表中取消映射。主机不能读取、写入或执行客户机内存。
3. **共享内存**——显式共享的区域，同时映射在主机和客户机的 Stage-2 页表中。用于 virtio 通信。

这一设计意味着，即使是主机上的内核级漏洞利用也无法读取 pVM（保护虚拟机）的私有内存。虚拟机监控器会拦截并验证所有内存映射操作。

### 56.2.3 pKVM 虚拟机监控器接口

pvmfw 文档位于 `packages/modules/Virtualization/guest/pvmfw/README.md`，其中规定了可供客户机使用的虚拟机监控器调用：

**内存管理：**

- `MEMINFO`（函数 ID `0xc6000002`）——查询内存颗粒信息
- `MEM_SHARE`（函数 ID `0xc6000003`）——与主机共享内存区域
- `MEM_UNSHARE`（函数 ID `0xc6000004`）——撤销主机对共享区域的访问

**MMIO 防护：**

- `MMIO_GUARD_INFO`（函数 ID `0xc6000005`）——查询 MMIO 防护信息
- `MMIO_GUARD_ENROLL`（函数 ID `0xc6000006`）——启用 MMIO 防护
- `MMIO_GUARD_MAP`（函数 ID `0xc6000007`）——映射 MMIO 区域
- `MMIO_GUARD_UNMAP`（函数 ID `0xc6000008`）——取消映射 MMIO 区域

**标准 ARM 接口：**

- ARM SMCCC v1.1——调用约定
- PSCI v1.0——电源状态协调（复位、关机）
- TRNG v1.0——真随机数生成

### 56.2.4 阶段 2 页表管理

当 pKVM 启动一个保护虚拟机时，它会创建一组专用的 Stage-2 页表。关键操作如下：

```mermaid
sequenceDiagram
    participant Host as Host Kernel
    participant pKVM as pKVM (EL2)
    participant S2 as Stage-2 Tables

    Host->>pKVM: Create VM (KVM_CREATE_VM)
    pKVM->>S2: Allocate guest Stage-2 tables
    pKVM->>S2: Remove guest pages from host Stage-2

    Note over pKVM,S2: Guest memory now invisible to host

    Host->>pKVM: Map shared memory region
    pKVM->>S2: Map region in both host and guest Stage-2

    Note over pKVM,S2: Shared region for virtio transport
```

### 56.2.5 pKVM 加载 pvmfw

当 VMM（虚拟机监视器）请求一个保护虚拟机时，pKVM 将 pvmfw 从受保护内存区域加载到客户机的地址空间中。该区域由 Android 引导加载程序（ABL）准备，并通过设备树预留内存节点描述：

```
reserved-memory {
    pkvm_guest_firmware {
        compatible = "linux,pkvm-guest-firmware-memory";
        reg = <0x0 0x80000000 0x40000>;
        no-map;
    }
}
```

关于 pvmfw 加载的要点：

1. 虚拟机监控器不解释 pvmfw——它仅保护并加载预先准备好的二进制文件。
2. pvmfw 二进制文件在客户机地址空间中必须 4KiB 对齐。
3. 配置数据附加到 pvmfw，并包含在同一受保护区域中。
4. 一旦加载，pvmfw 成为虚拟机（VM）的入口点，在任何客户机代码之前执行。

### 56.2.6 内存共享协议

对于 virtio 通信，客户机内存必须显式地与主机共享。共享协议使用超级调用（hypercall）：

```mermaid
sequenceDiagram
    participant Guest as Guest (pvmfw/kernel)
    participant pKVM as pKVM Hypervisor
    participant Host as Host (crosvm)

    Guest->>pKVM: MEM_SHARE(page_addr)
    pKVM->>pKVM: Map page in host Stage-2
    pKVM-->>Guest: Success

    Note over Guest,Host: Host can now access the shared page

    Guest->>pKVM: MEM_UNSHARE(page_addr)
    pKVM->>pKVM: Unmap page from host Stage-2
    pKVM-->>Guest: Success

    Note over Guest,Host: Host can no longer access the page
```

客户机负责确保敏感数据永远不会放置在共享内存区域中。pvmfw 固件在将控制权移交给客户机内核之前，为 virtio 传输处理初始内存共享。

### 56.2.7 MMIO 防护

MMIO 防护机制防止客户机访问任意的 MMIO 区域。这很重要，因为在虚拟机中，MMIO 访问通常会被虚拟机监控器捕获并转发给 VMM。恶意的 VMM 可能会呈现虚假的设备响应。启用 MMIO 防护后：

1. 客户机必须显式注册 MMIO 防护（`MMIO_GUARD_ENROLL`）。
2. 只有已映射的 MMIO 区域（`MMIO_GUARD_MAP`）才会向 VMM 生成捕获。
3. 对未映射 MMIO 区域的访问会触发中止，而不是捕获。

这限制了来自可能被攻破的 VMM 的攻击面。
## 56.3 crosvm：虚拟机监视器

### 56.3.1 概述

crosvm 是一个基于 Rust 的虚拟机监视器（VMM），最初源于 ChromiumOS，后被 Android 用于 AVF。它管理虚拟机的生命周期，提供虚拟硬件设备，并充当主机内核与客户机之间的接口。

`external/crosvm/ARCHITECTURE.md` 文档描述了其核心设计原则：

> crosvm 的主要特性是：
>
> - 每个虚拟设备一个进程，通过 Linux 上的 fork 实现
> - 每个进程使用 minijail 进行沙箱化
> - 支持多种 CPU 架构、操作系统和虚拟机监控器
> - 使用 Rust 编写，确保安全性和可靠性

### 56.3.2 启动序列

crosvm 虚拟机会话遵循一个定义明确的启动序列，记录在 `external/crosvm/ARCHITECTURE.md` 中：

```mermaid
graph TB
    A["main.rs: Parse CLI args into Config"] --> B["run_config: Setup VM"]
    B --> C["Load Linux kernel (ELF/bzImage)"]
    C --> D["Create control sockets"]
    D --> E["Arch::build_vm\n(aarch64/x86_64/riscv64)"]
    E --> F["create_devices\n(PCI + virtio devices)"]
    F --> G["Arch::assign_pci_addresses"]
    G --> H["Arch::generate_pci_root\n(jail devices with minijail)"]
    H --> I["RunnableLinuxVm\n(VCPUs + control loop)"]
    I --> J["Run until shutdown"]
```

从 `external/crosvm/src/main.rs` 中的顶层 `run_vm` 函数：

```rust
fn run_vm(cmd: RunCommand, log_config: LogConfig) -> Result<CommandStatus> {
    let cfg = match TryInto::<Config>::try_into(cmd) {
        Ok(cfg) => cfg,
        Err(e) => {
            eprintln!("{}", e);
            return Err(anyhow!("{}", e));
        }
    };
    // ...
    let exit_state = crate::sys::run_config(cfg)?;
    Ok(CommandStatus::from(exit_state))
}
```

### 56.3.3 退出状态

crosvm 定义了特定的退出码，用于区分不同的虚拟机终止条件，定义在 `external/crosvm/src/main.rs` 中：

```rust
#[repr(i32)]
enum CommandStatus {
    /// Exit with success. Also used to mean VM stopped successfully.
    SuccessOrVmStop = 0,
    /// VM requested reset.
    VmReset = 32,
    /// VM crashed.
    VmCrash = 33,
    /// VM exit due to kernel panic in guest.
    GuestPanic = 34,
    /// Invalid argument was given to crosvm.
    InvalidArgs = 35,
    /// VM exit due to vcpu stall detection.
    WatchdogReset = 36,
}
```

这些退出码使 `virtmgr` 能够确定虚拟机终止的原因，并向虚拟机所有者报告相应的死亡原因。

### 56.3.4 架构支持

crosvm 支持三种 CPU 架构，每种架构都有专用的模块：

| 架构 | 源代码目录 | 关键组件 |
|---|---|---|
| AArch64 | `external/crosvm/aarch64/src/` | FDT 生成、GIC 设置、PSCI |
| x86_64 | `external/crosvm/x86_64/src/` | ACPI 表、CPUID、GDT、启动参数 |
| RISC-V 64 | `external/crosvm/riscv64/src/` | FDT 生成、SBI 接口 |

每种架构都实现了 `Arch` trait，包含以下关键方法：

- `build_vm()` —— 创建架构特定的虚拟机配置
- `assign_pci_addresses()` —— 分配 PCI 总线地址
- `generate_pci_root()` —— 构建 PCI 设备树

x86_64 模块包含 ARM 上不需要的额外组件：

```
external/crosvm/x86_64/src/
    acpi.rs        # ACPI table generation
    bootparam.rs   # Linux boot parameter structure
    bzimage.rs     # bzImage kernel loading
    cpuid.rs       # CPUID emulation
    fdt.rs         # Flattened Device Tree
    gdb.rs         # GDB stub for debugging
    gdt.rs         # Global Descriptor Table
    interrupts.rs  # Interrupt handling
    mpspec.rs      # Multiprocessor specification
```

### 56.3.5 每设备进程沙箱化

crosvm 最突出的架构特性是其每设备进程模型。每个虚拟设备运行在独立的 fork 进程中，并使用 minijail 进行沙箱化：

```mermaid
graph TB
    subgraph "crosvm main process"
        MAIN["Main Control Loop"]
        VCPU1["VCPU 0 Thread"]
        VCPU2["VCPU 1 Thread"]
    end

    subgraph "Device Processes (forked + sandboxed)"
        BLK["Block Device\n(minijail)"]
        NET["Net Device\n(minijail)"]
        RNG["RNG Device\n(minijail)"]
        CONSOLE["Console Device\n(minijail)"]
        VSOCK["Vsock Device\n(minijail)"]
    end

    MAIN -->|"ProxyDevice"| BLK
    MAIN -->|"ProxyDevice"| NET
    MAIN -->|"ProxyDevice"| RNG
    MAIN -->|"ProxyDevice"| CONSOLE
    MAIN -->|"ProxyDevice"| VSOCK

    VCPU1 -->|"Bus lookup"| MAIN
    VCPU2 -->|"Bus lookup"| MAIN
```

如架构文档所述：

> 在设备创建例程期间，每个设备将被创建，然后包装在 `ProxyDevice` 中，该设备将在内部 `fork`（但不 `exec`）并使用 minijail 对设备进行沙箱化，同时为主进程释放该设备。设备能与主进程进行的唯一交互是通过代理的 `BusDevice` trait 方法、共享内存映射（如客户机内存）以及该设备安全策略明确允许的文件描述符。

### 56.3.6 Minijail 沙箱化

每个设备进程使用 minijail 进行沙箱化，利用了 Linux 命名空间和 seccomp 过滤器。Seccomp 策略是架构特定的：

```
external/crosvm/jail/seccomp/
    aarch64/           # ARM64 seccomp policies
    x86_64/            # x86_64 seccomp policies
    riscv64/           # RISC-V seccomp policies
```

每个设备都有自己的 seccomp 策略文件，仅白名单列出其所需的系统调用。策略文件包含一个公共基础（`common_device.policy`）并添加设备特定的系统调用。

沙箱化提供了纵深防御：即使恶意客户机攻破了虚拟设备进程，攻击者也只能在隔离的命名空间内使用极少的系统调用。

### 56.3.7 虚拟机监控器抽象层

crosvm 通过一个抽象层支持多种虚拟机监控器后端：

```
external/crosvm/hypervisor/src/
    lib.rs          # Trait definitions
    kvm/            # Linux KVM backend
    geniezone/      # MediaTek GenieZone
    gunyah/         # Qualcomm Gunyah
    halla/          # (development backend)
    haxm/           # Intel HAXM (for Windows)
    whpx/           # Windows Hypervisor Platform
```

在 Android 上，主要后端是 KVM（包括用于受保护虚拟机的 pKVM）。`external/crosvm/hypervisor/src/` 中的虚拟机监控器模块提供了：

```
hypervisor/src/
    aarch64.rs      # ARM64-specific hypervisor traits
    x86_64.rs       # x86_64-specific hypervisor traits
    riscv64.rs      # RISC-V specific hypervisor traits
    caps.rs         # Capability detection
```

### 56.3.8 设备模型

crosvm 设备模型构建在 traits 的层次结构之上：

```mermaid
classDiagram
    class BusDevice {
        <<trait>>
        +read(offset, data)
        +write(offset, data)
    }

    class PciDevice {
        <<trait>>
        +config_space_read()
        +config_space_write()
        +preferred_address()
    }

    class VirtioDevice {
        <<trait>>
        +device_type()
        +queue_max_sizes()
        +features()
        +activate(memory, interrupt, queues)
    }

    class VirtioPciDevice {
        -virtio_device: VirtioDevice
    }

    class ProxyDevice {
        -child_pid: pid_t
    }

    BusDevice <|-- PciDevice : "blanket impl"
    PciDevice <|.. VirtioPciDevice
    VirtioDevice <|.. VirtioPciDevice : "wraps"
    BusDevice <|.. ProxyDevice : "proxies via fork"
```

如 ARCHITECTURE.md 所述：

> crosvm 设备模型的根是 `Bus` 结构及其同伴 `BusDevice` trait。`Bus` 结构是一个虚拟计算机总线，用于模拟内存映射 I/O 总线以及 x86 虚拟机的 I/O 端口。

virtio 设备实现包括：

| 设备 | 源文件 | 用途 |
|---|---|---|
| Block | `devices/src/virtio/block/` | 磁盘 I/O |
| Net | `devices/src/virtio/net.rs` | 网络 I/O |
| Console | `devices/src/virtio/console/` | 串行控制台 |
| RNG | `devices/src/virtio/rng.rs` | 随机数生成 |
| Vsock | `devices/src/virtio/vsock/` | 主机-客户机套接字通信 |
| Balloon | `devices/src/virtio/balloon.rs` | 内存气球 |
| SCSI | `devices/src/virtio/scsi/` | SCSI 设备模拟 |
| Sound | `devices/src/virtio/snd/` | 音频设备 |
| GPU | `devices/src/virtio/gpu/` | 图形渲染 |
| IOMMU | `devices/src/virtio/iommu.rs` | I/O 内存管理 |
| Pmem | `devices/src/virtio/pmem.rs` | 持久内存 |
| Filesystem | `devices/src/virtio/fs/` | 共享文件系统（virtio-fs） |
| TPM | `devices/src/virtio/tpm.rs` | 可信平台模块 |

### 56.3.9 GuestMemory 架构

客户机内存管理是一个关键子系统。ARCHITECTURE.md 描述了五种相关类型：

- **`GuestMemory`** —— 对所有客户机内存的引用。可以克隆，但底层内存始终相同。使用 `MemoryMapping` 和 `SharedMemory` 实现。对于非受保护虚拟机，它映射到主机地址空间，但非连续。

- **`SharedMemory`** —— 封装一个 `memfd`。可以使用 `MemoryMapping` 映射。不可克隆。

- **`VolatileMemory`** —— 用于通用访问非连续内存的 trait。`GuestMemory` 实现了此 trait。

- **`VolatileSlice`** —— 类似于 Rust 切片，但数据可异步更改。对于散聚表条目很有用。

- **`MemoryMapping`** —— 对 `mmap`/`munmap` 的安全封装。提供 RAII 语义。禁止通过 Rust 引用访问；请使用 `VolatileSlice`。

对于受保护虚拟机，客户机内存不映射到主机地址空间 —— pKVM 虚拟机监控器阻止了这一点。用于 virtio 传输的共享内存区域是例外。

### 56.3.10 虚拟机控制套接字

crosvm 使用 Unix 域套接字在主进程与设备进程之间进行进程间通信。来自架构文档：

> 对于设备需要对全局虚拟机状态执行的操作，例如映射到客户机内存地址空间，有虚拟机控制套接字。套接字会根据处理的请求和响应类型分为几种。这还在设备被恶意客户机攻破时提供了基本的安全权限分离。

控制套接字类型处理：

- 内存映射请求
- MSI 路由分配
- 客户机内存注册/注销
- 虚拟机状态更改（暂停、恢复、重置）

外部控制可通过 `--socket` 参数进行，通过 `crosvm_control` 库或 CLI 子命令（如 `crosvm stop`）访问。

### 56.3.11 WaitContext 事件循环

大多数 crosvm 线程使用 `WaitContext` 作为其事件循环。这是对 `epoll`（Linux）和 `WaitForMultipleObjects`（Windows）的跨平台抽象：

```rust
// Conceptual event loop (simplified)
#[derive(EventToken)]
enum Token {
    VirtioQueue,
    InterruptResample,
    Kill,
}

let wait_ctx = WaitContext::new()?;
wait_ctx.add(&queue_evt, Token::VirtioQueue)?;
wait_ctx.add(&interrupt_resample, Token::InterruptResample)?;
wait_ctx.add(&kill_evt, Token::Kill)?;

loop {
    let events = wait_ctx.wait()?;
    for event in events {
        match event.token {
            Token::VirtioQueue => { /* process queue */ },
            Token::InterruptResample => { /* resample interrupt */ },
            Token::Kill => return Ok(()),
        }
    }
}
```

### 56.3.12 代码组织

crosvm 代码库以 Rust crate 的形式组织，记录在 `external/crosvm/ARCHITECTURE.md` 中：

```
external/crosvm/
    src/                  # Top-level binary frontend
    aarch64/              # ARM64 architecture support
    x86_64/               # x86_64 architecture support
    riscv64/              # RISC-V 64 architecture support
    base/                 # Cross-platform safe wrappers
    cros_async/           # Async runtime (io_uring + epoll)
    devices/              # Virtual device implementations
    disk/                 # Disk image manipulation (raw, qcow)
    hypervisor/           # Hypervisor abstraction layer
    jail/                 # Minijail sandboxing helpers
    jail/seccomp/         # Per-architecture seccomp policies
    kernel_loader/        # Kernel image loading
    kvm_sys/              # KVM ioctl structures
    kvm/                  # KVM wrapper
    net_util/             # TUN/TAP device creation
    sync/                 # Custom Mutex/Condvar
    vfio_sys/             # VFIO structures for device passthrough
    vhost/                # Vhost device wrappers
    virtio_sys/           # Virtio kernel interface
    vm_control/           # VM IPC definitions
    vm_memory/            # VM memory objects
```

---
## 56.4 Microdroid

### 56.4.1 概述

Microdroid 是一个最小化的 Android 发行版，专门设计用于在 AVF（Android Virtualization Framework）虚拟机内运行。如 `packages/modules/Virtualization/build/microdroid/README.md` 所述：

> Microdroid 是 Android 的一个（非常）轻量级版本，旨在运行在设备端虚拟机上。它由与常规 Android 相同的源代码构建，但体积小得多；没有系统服务、没有硬件抽象层（HALs）、没有 GUI 等。它仅用于承载无头（headless）和原生工作负载。

### 56.4.2 Microdroid 移除了什么

与完整版 Android 相比，Microdroid 几乎移除了所有组件：

| 组件 | 完整版 Android | Microdroid |
|---|---|---|
| 系统服务（System Server） | 有 | 无 |
| 硬件抽象层（Hardware Abstraction Layers） | 全套 | 无 |
| 图形用户界面（GUI）/SurfaceFlinger | 有 | 无 |
| 包管理服务（Package Manager） | 有 | 无 |
| 电话（Telephony） | 有 | 无 |
| 蓝牙（Bluetooth） | 有 | 无 |
| WiFi 栈 | 有 | 无 |
| 相机（Camera） | 有 | 无 |
| 音频服务（Audio service） | 有 | 无 |
| 安全增强型 Linux（SELinux）策略 | 完整 | 最小化 |
| init 脚本 | 数百 | 一个（init.rc） |

Microdroid 保留的组件：

- Linux 内核（Linux kernel）
- Bionic libc
- Init 进程（最小化配置）
- APEX 守护进程（虚拟机模式）
- `microdroid_manager`（工作负载编排）
- Tombstoned（崩溃报告）
- 基本文件系统支持

### 56.4.3 虚拟机配置

Microdroid 虚拟机通过 JSON 文件进行配置。来自 `packages/modules/Virtualization/build/microdroid/microdroid.json` 的基础配置：

```json
{
  "kernel": "/apex/com.android.virt/etc/fs/microdroid_kernel",
  "disks": [
    {
      "partitions": [
        {
          "label": "vbmeta_a",
          "path": "/apex/com.android.virt/etc/fs/microdroid_vbmeta.img"
        },
        {
          "label": "system_a",
          "path": "/apex/com.android.virt/etc/fs/microdroid.img"
        }
      ],
      "writable": false
    }
  ],
  "memory_mib": 256,
  "console_input_device": "hvc0",
  "platform_version": "~1.0"
}
```

此配置指定：

- **内核（Kernel）** —— Microdroid 内核二进制文件的路径
- **磁盘（Disks）** —— 磁盘镜像，包括 `vbmeta_a`（用于验证启动）和 `system_a`（只读系统镜像 `microdroid.img`）
- **内存（Memory）** —— 默认分配 256 MiB
- **控制台（Console）** —— `hvc0` 用于 virtio 控制台 I/O

### 56.4.4 启动过程

Microdroid 的启动过程受到严格控制：

```mermaid
sequenceDiagram
    participant PVMFW as pvmfw
    participant KERNEL as Microdroid Kernel
    participant INIT as init
    participant APEXD as apexd-vm
    participant MM as microdroid_manager
    participant PAYLOAD as VM Payload

    PVMFW->>KERNEL: Verify and boot kernel
    KERNEL->>INIT: Start init process

    INIT->>INIT: Mount cgroups
    INIT->>INIT: Start ueventd
    INIT->>INIT: Apply debug policy

    INIT->>MM: Start microdroid_manager
    MM->>MM: Setup APK verification
    MM->>APEXD: Start apexd in VM mode
    APEXD-->>INIT: apexd.status = ready

    INIT->>INIT: perform_apex_config
    INIT->>INIT: Set apex_config.done = true

    MM->>MM: Setup payload config
    MM->>INIT: Set microdroid_manager.config_done = 1

    INIT->>INIT: Mount /data (tmpfs, 128MB)
    INIT->>INIT: Set dev.bootcomplete = 1

    MM->>PAYLOAD: Launch payload (.so)
    PAYLOAD->>PAYLOAD: AVmPayload_main()
```

来自 `packages/modules/Virtualization/build/microdroid/init.rc` 的 init.rc 揭示了启动编排：

```
on init
    mkdir /mnt/apk 0755 root root
    mkdir /mnt/extra-apk 0755 root root
    mkdir /mnt/tenant-apk 0755 root root

    # Microdroid_manager starts apkdmverity/zipfuse/apexd
    start microdroid_manager

    # Wait for apexd to finish activating APEXes
    wait_for_prop apexd.status ready
    perform_apex_config

    # Notify microdroid_manager that APEX config is done
    setprop apex_config.done true
```

### 56.4.5 文件系统布局

Microdroid 使用来自 `packages/modules/Virtualization/build/microdroid/fstab.microdroid` 的最小化文件系统布局：

```
/dev/block/by-name/system /system erofs noatime,ro wait,slotselect,avb=vbmeta,first_stage_mount
/dev/block/by-name/microdroid-vendor /vendor ext4 noatime,ro,errors=panic wait,first_stage_mount,avb_hashtree_digest=/proc/device-tree/avf/vendor_hashtree_descriptor_root_digest
```

关键文件系统特性：

- **根（Root）** —— 只读，在 post-fs 后重新挂载
- **/system** —— 只读 `erofs`，通过 AVB（Android Verified Boot）验证启动（`avb=vbmeta`）
- **/vendor** —— 可选，通过哈希树摘要（hashtree digest）验证
- **/data** —— tmpfs（128 MiB），临时
- **/mnt/apk** —— 工作负载 APK 的挂载点
- **/mnt/encryptedstore** —— 加密持久存储

### 56.4.6 供应商镜像支持

Microdroid 支持可选的供应商分区（vendor partition）用于设备特定模块。受保护与非受保护虚拟机的供应商镜像验证过程不同：

**非受保护虚拟机：**
`virtualizationmanager` 创建一个包含供应商哈希树摘要的设备树二进制对象覆盖（DTBO），并通过 crosvm 将其传递给虚拟机。该摘要来自宿主机 Android 设备树下的 `/avf/reference/`。

**受保护虚拟机：**
包含在 pvmfw（受保护虚拟机固件）配置数据中的虚拟机参考设备树（VM reference DT）用于额外验证。引导加载程序将供应商哈希树摘要追加到虚拟机参考 DT。pvmfw 会验证：如果虚拟机设备树中存在匹配的属性，其值必须与参考值完全一致。

来自 Microdroid README：

> 对于受保护虚拟机（pVM），包含在 pvmfw 配置数据中的虚拟机参考 DT 还用于验证供应商哈希树摘要。引导加载程序应基于 fstab.microdroid 将供应商哈希树摘要追加到虚拟机参考 DT。

### 56.4.7 虚拟机工作负载 API

VM Payload API 提供了在 Microdroid 虚拟机内运行的代码的接口。它是一个 C API，定义在 `packages/modules/Virtualization/libs/libvm_payload/`：

```c
// Entry point for VM payload code
extern "C" int AVmPayload_main() {
    printf("Hello Microdroid!\n");
    // Use VM Payload APIs here
}
```

可用的 API 包括：

- `AVmPayload_requestAttestation()` —— 请求远程证明（remote attestation）
- `AVmPayload_runVsockRpcServer()` —— 通过 vsock 托管 binder 服务器
- 密钥派生与密封函数
- NDK 子集：libc、logging、NdkBinder

构建一个虚拟机工作负载需要两个构建模块：

```blueprint
// The payload shared library
cc_library_shared {
    name: "MyMicrodroidPayload",
    srcs: ["**/*.cpp"],
    sdk_version: "current",
}

// The host app that contains the payload
android_app {
    name: "MyApp",
    srcs: ["**/*.java"],
    jni_libs: ["MyMicrodroidPayload"],
    use_embedded_native_libs: true,
    sdk_version: "current",
}
```

### 56.4.8 平台前提条件

Microdroid 需要满足以下条件：

1. **64 位目标** —— x86_64 或 arm64。不支持 32 位。
2. **com.android.virt APEX** —— 必须预装到设备上。
3. **KVM 支持** —— `/dev/kvm` 必须存在。
4. **对于受保护虚拟机** —— pKVM 管理程序（hypervisor）必须处于激活状态。

可以通过在产品构建文件中添加以下内容将 APEX 添加到产品中：

```makefile
$(call inherit-product, packages/modules/Virtualization/build/apex/product_packages.mk)
```

### 56.4.9 加密存储

Microdroid 支持为需要在重启后保留数据的虚拟机提供加密持久存储。加密存储由宿主机上的一个文件支持，并挂载在 VM 内的 `/mnt/encryptedstore`。

来自 init.rc：

```
on property:microdroid_manager.encrypted_store.status=mounted
    restorecon /mnt/encryptedstore
    # Performance tuning for storage
    write /proc/sys/vm/compaction_proactiveness 0
    write /sys/module/dm_verity/parameters/prefetch_cluster 0
    write /proc/sys/vm/swappiness 100
    setprop microdroid_manager.encrypted_store.status ready
```

加密密钥从虚拟机的设备身份组合引擎（DICE）链派生，确保只有同一虚拟机实例（具有相同的代码和配置）才能解密数据。
## 56.5 pVM 固件（pVM Firmware）

### 56.5.1 目的与威胁模型（Purpose and Threat Model）

pVM 固件（pvmfw）是在受保护虚拟机（protected VM）内部执行的第一个代码。它作为 VM 的信任根（root of trust），在允许任何客户代码运行之前验证客户环境。

来自 `packages/modules/Virtualization/guest/pvmfw/README.md`：

> 由于 pVM 由运行在不可信宿主机（host）上的 VMM 管理，因此其配置的虚拟机也不可信。此外，即使上述隔离允许 pVM 保护其秘密免于宿主机访问，在启动过程中配置这些秘密也无济于事。具体而言，威胁模型禁止宿主机拥有对这些秘密的任何访问权限，从而阻止 VMM 将这些秘密传递给 pVM。

威胁模型假设：

- 宿主机操作系统可能完全被攻陷
- VMM（crosvm）可能是恶意的
- 虚拟机监视器（pKVM）和 pvmfw 本身是可信任的
- 设备硬件（包括直到 pvmfw 加载的固件）是可信任的

### 56.5.2 源码架构（Source Architecture）

pvmfw 源码位于 `packages/modules/Virtualization/guest/pvmfw/src/`，是一个 `no_std` Rust 二进制文件：

```rust
// packages/modules/Virtualization/guest/pvmfw/src/main.rs
#![no_main]
#![no_std]

extern crate alloc;

mod arch;
mod bootargs;
mod config;
mod device_assignment;
mod dice;
mod entry;
mod fdt;
mod gpt;
mod instance;
mod memory;
mod rollback;
```

`no_std` 约束意味着 pvmfw 在没有标准库的情况下运行——默认情况下它没有堆分配器（使用配置的分配器）、没有文件系统，也没有操作系统服务。这最小化了可信计算基（trusted computing base）。

### 56.5.3 入口点与启动流程（Entry Point and Boot Flow）

位于 `packages/modules/Virtualization/guest/pvmfw/src/entry.rs` 的入口点定义了启动参数和初始化序列：

```rust
pub struct BootArgs {
    /// Address of FDT
    pub fdt: Option<usize>,
    /// Address of first byte in payload image
    pub payload_start: Option<usize>,
    /// Size of payload in bytes
    pub payload_size: Option<usize>,
    /// Address of Linux x86 boot params structure
    pub boot_params: Option<usize>,
}
```

平台特定的参数解析处理了 AArch64 和 x86_64 之间的差异：

```rust
pub fn from_vmbase_args(argv: &[usize]) -> Self {
    cfg_if::cfg_if! {
        if #[cfg(target_arch = "aarch64")] {
            Self {
                fdt: argv.first().copied(),
                payload_start: argv.get(1).copied(),
                payload_size: argv.get(2).copied(),
                boot_params: None,
            }
        } else if #[cfg(target_arch = "x86_64")] {
            Self {
                fdt: None,
                payload_start: None,
                payload_size: None,
                boot_params: argv.get(1).copied(),
            }
        }
    }
}
```

### 56.5.4 主验证流程（Main Verification Flow）

位于 `packages/modules/Virtualization/guest/pvmfw/src/main.rs` 的 `main` 函数编排了整个验证过程：

```mermaid
graph TB
    START["pvmfw entry"] --> PARSE_DICE["Parse DICE handover"]
    PARSE_DICE --> CHECK_DEBUG["Check debug policy consistency"]
    CHECK_DEBUG --> VERIFY_BOOT["Verify guest kernel (AVB)"]
    VERIFY_BOOT --> SANITIZE_DT["Sanitize device tree"]
    SANITIZE_DT --> PARSE_RESMEM["Parse reserved memory"]
    PARSE_RESMEM --> ROLLBACK["Perform rollback protection"]
    ROLLBACK --> DICE_DERIVE["Derive next-stage DICE secrets"]
    DICE_DERIVE --> KASLR["Generate KASLR seed"]
    KASLR --> MODIFY_FDT["Modify FDT for next stage"]
    MODIFY_FDT --> UNSHARE["Unshare memory from host"]
    UNSHARE --> JUMP["Jump to guest kernel"]
```

源码中核心的 `main` 函数签名：

```rust
fn main<'a>(
    untrusted_fdt: &mut Fdt,
    signed_kernel: &[u8],
    ramdisk: Option<&[u8]>,
    current_dice_handover: Option<&[u8]>,
    mut debug_policy: Option<&[u8]>,
    vm_dtbo: Option<&mut [u8]>,
    vm_ref_dt: Option<&[u8]>,
    reserved_mem: Option<&[u8]>,
) -> Result<(&'a [u8], bool), RebootReason> {
    info!("pVM firmware");
    // ...
}
```

### 56.5.5 验证启动（Verified Boot）

pvmfw 使用 Android 验证启动（Android Verified Boot，AVB）来验证客户内核和可选的 ramdisk。验证使用了一个嵌入的公钥：

```rust
/// Trusted public key, used during verification of the signed kernel & ramdisk.
const PUBLIC_KEY: &[u8] = include_bytes!(
    concat!(env!("OUT_DIR"), "/pvmfw_embedded_key_pub.bin")
);
```

验证启动流程：

```rust
fn perform_verified_boot<'a>(
    signed_kernel: &[u8],
    ramdisk: Option<&[u8]>,
) -> Result<(VerifiedBootData<'a>, bool, usize), RebootReason> {
    let verified_boot_data = verify_payload(signed_kernel, ramdisk, PUBLIC_KEY)
        .map_err(|e| {
            error!("Failed to verify the payload: {e}");
            RebootReason::PayloadVerificationError
        })?;
    let debuggable = verified_boot_data.debug_level != DebugLevel::None;
    let guest_page_size = verified_boot_data.page_size.unwrap_or(SIZE_4KB);
    Ok((verified_boot_data, debuggable, guest_page_size))
}
```

### 56.5.6 DICE 派生（DICE Derivation）

验证完成后，pvmfw 派生出下一阶段的 DICE 秘密。位于 `packages/modules/Virtualization/guest/pvmfw/src/dice/mod.rs` 的 DICE 模块处理此过程：

```rust
// DICE Configuration Descriptor keys
const COMPONENT_NAME_KEY: i64 = -70002;
const SECURITY_VERSION_KEY: i64 = -70005;
const RKP_VM_MARKER_KEY: i64 = -70006;
const INSTANCE_HASH_KEY: i64 = -71003;
```

派生过程：

1. 解析传入的 DICE 移交数据（CDI + 证书链）
2. 从验证启动数据计算部分 DICE 输入
3. 合并实例哈希（instance hash）（用于按 VM 区分）
4. 执行回滚保护（rollback protection）
5. 派生出下一阶段的 CDI 和证书

```rust
fn perform_dice_derivation(
    dice_handover_bytes: &[u8],
    dice_context: DiceContext,
    dice_inputs: PartialInputs,
    salt: &[u8; HIDDEN_SIZE],
    defer_rollback_protection: bool,
    next_dice_handover: &mut [u8],
) -> Result<(), RebootReason> {
    dice_inputs
        .write_next_handover(
            dice_handover_bytes.as_ref(),
            salt,
            defer_rollback_protection,
            next_dice_handover,
            dice_context,
        )
        .map_err(|e| {
            error!("Failed to derive next-stage DICE secrets: {e:?}");
            RebootReason::SecretDerivationError
        })?;
    Ok(())
}
```

实例特定的盐（instance-specific salt）确保具有相同负载的不同 VM 实例获得不同的秘密：

```rust
fn salt_from_instance_id(fdt: &Fdt) -> Result<Option<Hidden>, RebootReason> {
    let Some(id) = read_instance_id(fdt).map_err(|e| {
        error!("Failed to get instance-id in DT: {e}");
        RebootReason::InvalidFdt
    })?
    else {
        return Ok(None);
    };
    let salt = Digester::sha512()
        .digest(&[&b"InstanceId:"[..], id].concat())
        // ...
    Ok(Some(salt))
}
```

### 56.5.7 重启原因（Reboot Reasons）

pvmfw 定义了特定的重启原因，用于诊断启动失败。来自 `packages/modules/Virtualization/guest/pvmfw/src/entry.rs`：

```rust
pub enum RebootReason {
    InvalidDiceHandover,       // "PVM_FIRMWARE_INVALID_DICE_HANDOVER"
    InvalidConfig,             // "PVM_FIRMWARE_INVALID_CONFIG_DATA"
    InternalError,             // "PVM_FIRMWARE_INTERNAL_ERROR"
    InvalidFdt,                // "PVM_FIRMWARE_INVALID_FDT"
    InvalidPayload,            // "PVM_FIRMWARE_INVALID_PAYLOAD"
    InvalidRamdisk,            // "PVM_FIRMWARE_INVALID_RAMDISK"
    PayloadVerificationError,  // "PVM_FIRMWARE_PAYLOAD_VERIFICATION_FAILED"
    SecretDerivationError,     // "PVM_FIRMWARE_SECRET_DERIVATION_FAILED"
}
```

每个原因在重启前写入专用控制台：

```rust
const REBOOT_REASON_CONSOLE: usize = 1;
console_writeln!(REBOOT_REASON_CONSOLE, "{}", reboot_reason.as_avf_reboot_string())
    .unwrap();
reboot()
```

### 56.5.8 配置数据格式（Configuration Data Format）

pvmfw 接收由引导加载程序附加到其二进制文件末尾的配置数据。配置使用来自 `packages/modules/Virtualization/guest/pvmfw/src/config/mod.rs` 的带版本号头部格式：

```rust
#[repr(C, packed)]
#[derive(Clone, Copy, Debug, FromBytes, Immutable, KnownLayout)]
struct Header {
    /// Magic number; must be `Header::MAGIC`.
    magic: u32,
    /// Version of the header format.
    version: Version,
    /// Total size of the configuration data.
    total_size: u32,
    /// Feature flags; currently reserved and must be zero.
    flags: u32,
}
```

配置数据内存布局：

```
+===============================+
|          pvmfw.bin            |
+~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~+
|  (Padding to 4KiB alignment)  |
+===============================+ <-- HEAD
|      Magic (= 0x666d7670)     |
+-------------------------------+
|           Version             |
+-------------------------------+
|   Total Size = (TAIL - HEAD)  |
+-------------------------------+
|            Flags              |
+-------------------------------+
|     Entry 0: DICE chain       |
|     Entry 1: Debug Policy     |
|     Entry 2: VM DTBO (v1.1)   |
|     Entry 3: VM ref DT (v1.2) |
|     Entry 4: Reserved Mem (v1.3)|
+-------------------------------+
|      Blob data follows...     |
+===============================+ <-- TAIL
```

### 56.5.9 配置版本（Configuration Versions）

配置格式经历了五个版本的演进：

**版本 1.0：**

- 条目 0：DICE 链移交（DICE chain handover）（必需）
- 条目 1：调试策略 DTBO（Debug policy DTBO）（可选）

**版本 1.1：**

- 条目 2：VM 设备分配 DTBO（VM Device Assignment DTBO）（可选，用于设备直通）

**版本 1.2：**

- 条目 3：VM 引用设备树（VM reference DT）（可选，用于安全属性传递）

**版本 1.3：**

- 条目 4：预留内存（Reserved memory）（可选，用于向特定客户传递机密数据）

**版本 1.4：**

- 条目 5：额外回滚信息（Extra rollback info，`ExtraRollback`）（可选）

`Entry` 枚举还定义了一个 `TrustedKeys` 条目（条目 6），但当前未在 `entry_count()` 中连接到任何配置版本。每个 blob 通过条目数组中的偏移量和大小来引用。缺失的可选条目其大小为零。

### 56.5.10 VBMeta 属性（VBMeta Properties）

AVF 定义了 pvmfw 识别的特殊 AVB VBMeta 描述符属性：

- **`com.android.virt.cap`**——能力列表（以管道符 `|` 分隔）：
  - `remote_attest`——硬编码的回滚保护索引
  - `secretkeeper_protection`——将回滚保护推迟给客户
  - `supports_uefi_boot`——以 EFI 负载（EFI payload）形式启动 VM（实验性）
  - `trusty_security_vm`——跳过回滚保护
- **`com.android.virt.page_size`**——客户页面大小，单位为 KiB（默认：4）
- **`com.android.virt.name`**——VM 名称，用于 DICE 证书：
  - `"rkp_vm"`——保留给远程密钥配置 VM（Remote Key Provisioning VM）
  - `"desktop-trusty"`——保留给 Trusty 桌面 TEE VM

### 56.5.11 移交给客户内核（Handover to Guest Kernel）

所有验证和派生完成后，pvmfw 准备客户环境并跳转到内核：

1. 取消所有非必要内存与宿主机共享
2. 取消所有 MMIO 区域与宿主机共享，UART 区域除外（如果可调试）
3. 刷新保留内存（DICE 移交数据、预留内存）
4. 计算内核入口点
5. 跳转到负载

DICE 链通过设备树预留内存节点传递给客户：

```
/ {
    reserved-memory {
        dice {
            compatible = "google,open-dice";
            no-map;
            reg = <0x0 0x7fe0000>, <0x0 0x1000>;
        };
    };
};
```

### 56.5.12 内存布局（Memory Layout）

pvmfw 在一个由 crosvm 受保护 VM 配置定义的固定内存布局中运行：

| 地址 | 大小 | 用途 |
|---|---|---|
| `0x7fc0_0000` | 可变 | pvmfw 二进制文件 + 配置数据 |
| `0x7fe0_0000` | 2 MiB | 临时内存 |
| `0x3f8` | MMIO | 用于日志的 16550 UART |
| PCI 总线 | MMIO | virtio 设备 |

### 56.5.13 开发工作流程（Development Workflow）

为了快速迭代，可以在不重新烧写设备分区的情况下构建和推送 pvmfw：

```shell
m pvmfw-tool pvmfw_bin
PVMFW_BIN=${ANDROID_PRODUCT_OUT}/system/etc/pvmfw.bin
DICE=${ANDROID_BUILD_TOP}/packages/modules/Virtualization/tests/pvmfw/assets/dice.dat

# Create pvmfw with test DICE chain
pvmfw-tool custom_pvmfw ${PVMFW_BIN} ${DICE}

# Push to device and set system property
adb push custom_pvmfw /data/local/tmp/pvmfw
adb root
adb shell setprop hypervisor.pvmfw.path /data/local/tmp/pvmfw

# Run a protected VM with the custom pvmfw
adb shell /apex/com.android.virt/bin/vm run-microdroid --protected
```

要完全绕过 pvmfw 运行（用于调试早期启动问题）：

```shell
adb shell 'setprop hypervisor.pvmfw.path "none"'
```

---
## 56.6 虚拟机服务架构

### 56.6.1 服务概述

AVF 用户空间服务架构由多个协同组件构成，负责管理虚拟机生命周期、安全性及通信：

```mermaid
graph TB
    subgraph "System Services"
        VS["VirtualizationService\n(android.system.virtualizationservice)"]
        MAINT["VirtualizationMaintenance"]
        RPC["RemotelyProvisionedComponent\n(avf)"]
    end

    subgraph "Per-VM Processes"
        VIRTMGR["virtmgr\n(VirtualizationService per-VM)"]
        CROSVM["crosvm\n(VM process)"]
        FD_SERVER["fd_server"]
    end

    subgraph "Client Tools"
        VM_CLI["vm CLI"]
        COMPOSD["composd"]
        APP["Android App"]
    end

    subgraph "HAL Services"
        CAPS["IVmCapabilitiesService"]
    end

    APP -->|"Java API"| VS
    VM_CLI -->|"Binder"| VS
    COMPOSD -->|"Binder"| VS
    VS -->|"spawn"| VIRTMGR
    VIRTMGR -->|"fork+exec"| CROSVM
    VIRTMGR -->|"spawn"| FD_SERVER
    VS -->|"Binder"| CAPS
    VS --> MAINT
    VS --> RPC
```

### 56.6.2 VirtualizationService

`VirtualizationService` 是管理全局虚拟机资源的核心守护进程。来自 `packages/modules/Virtualization/android/virtualizationservice/src/main.rs`：

```rust
fn try_main() -> Result<()> {
    // ...
    ProcessState::start_thread_pool();

    let service = VirtualizationServiceInternal::init();
    let internal_service =
        BnVirtualizationServiceInternal::new_binder(
            service.clone(), BinderFeatures::default()
        );
    register(INTERNAL_SERVICE_NAME, internal_service)?;

    if is_remote_provisioning_hal_declared().unwrap_or(false) {
        let remote_provisioning_service = remote_provisioning::new_binder();
        register(REMOTELY_PROVISIONED_COMPONENT_SERVICE_NAME,
                 remote_provisioning_service)?;
    }

    if cfg!(llpvm_changes) {
        let maintenance_service =
            BnVirtualizationMaintenance::new_binder(
                service.clone(), BinderFeatures::default()
            );
        register(MAINTENANCE_SERVICE_NAME, maintenance_service)?;
    }

    ProcessState::join_thread_pool();
    // ...
}
```

该服务最多注册三个 Binder 接口：

1. **`android.system.virtualizationservice`** —— 虚拟机管理的内部 API
2. **`android.hardware.security.keymint.IRemotelyProvisionedComponent/avf`** —— 远程密钥预置（若已声明）
3. **`android.system.virtualizationmaintenance`** —— 虚拟机维护操作

### 56.6.3 全局状态管理

`VirtualizationServiceInternal` 单例管理全局唯一资源：

```rust
pub struct VirtualizationServiceInternal {
    state: Arc<Mutex<GlobalState>>,
    display_service_set: Arc<Condvar>,
    shutdown_monitor: Arc<Mutex<ShutdownMonitor>>,
}
```

关键管理资源包括：

- **CID 分配** —— 每个虚拟机获得一个唯一的 vsock CID，范围为 2048-65535：

```rust
const GUEST_CID_MIN: Cid = 2048;
const GUEST_CID_MAX: Cid = 65535;
```

- **临时目录** —— 每个虚拟机的工作目录位于 `/data/misc/virtualizationservice/` 下
- **Tombstone 接收器** —— 收集虚拟机的崩溃转储
- **显示服务** —— 可选显示转发

### 56.6.4 AIDL 接口

VirtualizationService 暴露了丰富的 AIDL 接口。来自 `packages/modules/Virtualization/android/virtmgr/src/aidl.rs` 中的关键类型：

```rust
// VM configuration types
pub use VirtualMachineConfig::VirtualMachineConfig;
pub use VirtualMachineAppConfig::VirtualMachineAppConfig;
pub use VirtualMachineRawConfig::VirtualMachineRawConfig;
pub use VirtualMachineState::VirtualMachineState;

// VM lifecycle
pub use IVirtualMachine::IVirtualMachine;
pub use IVirtualMachineCallback::IVirtualMachineCallback;
pub use IVirtualizationService::IVirtualizationService;

// Security
pub use ISecretkeeper::ISecretkeeper;
pub use IAuthGraphKeyExchange::IAuthGraphKeyExchange;
pub use Certificate::Certificate;
```

### 56.6.5 虚拟机生命周期

虚拟机经历由服务管理的明确定义的生命周期：

```mermaid
stateDiagram-v2
    [*] --> NOT_STARTED: createVm
    NOT_STARTED --> STARTING: start
    STARTING --> STARTED: crosvm running
    STARTED --> READY: payload ready callback
    READY --> FINISHED: payload exits normally
    READY --> DEAD: crash / kill
    STARTED --> DEAD: crash / kill
    STARTING --> DEAD: boot failure
    FINISHED --> [*]
    DEAD --> [*]
```

来自 AIDL 定义的虚拟机状态：

```rust
fn state_to_str(vm_state: VirtualMachineState) -> &'static str {
    match vm_state {
        VirtualMachineState::NOT_STARTED => "NOT_STARTED",
        VirtualMachineState::STARTING => "STARTING",
        VirtualMachineState::STARTED => "STARTED",
        VirtualMachineState::READY => "READY",
        VirtualMachineState::FINISHED => "FINISHED",
        VirtualMachineState::DEAD => "DEAD",
        _ => "(invalid state)",
    }
}
```

### 56.6.6 虚拟机创建流程

创建并启动虚拟机的完整流程：

```mermaid
sequenceDiagram
    participant App as Android App
    participant VS as VirtualizationService
    participant VM as virtmgr
    participant CV as crosvm
    participant pKVM as pKVM
    participant Guest as Microdroid

    App->>VS: createVm(VirtualMachineConfig)
    VS->>VS: Allocate CID, create temp directory
    VS->>VM: Spawn virtmgr process

    App->>VM: start()
    VM->>VM: Prepare disk images
    VM->>VM: Create instance partition
    VM->>CV: Fork + exec crosvm
    CV->>pKVM: KVM_CREATE_VM (protected mode)
    pKVM->>pKVM: Load pvmfw into guest
    CV->>pKVM: KVM_RUN (start VCPUs)

    Note over pKVM,Guest: pvmfw verifies kernel, derives DICE

    Guest->>Guest: Boot Microdroid
    Guest->>Guest: Start microdroid_manager
    Guest->>Guest: Launch payload

    Guest-->>VM: Payload ready callback (vsock)
    VM-->>App: onPayloadReady()

    Note over App,Guest: VM is now READY

    App->>VM: stop()
    VM->>Guest: shutdown() via guest agent
    Guest->>Guest: sys.powerctl = shutdown
    Guest->>Guest: SIGTERM to services
    Guest-->>CV: VM exits
    CV-->>VM: Process exit
    VM-->>App: onDied()
```

### 56.6.7 vm CLI 工具

位于 `packages/modules/Virtualization/android/vm/src/main.rs` 的 `vm` 命令行工具提供对虚拟机操作的 Shell 访问：

```rust
#[derive(Parser)]
enum Opt {
    /// Check if the feature is enabled on device.
    CheckFeatureEnabled { feature: String },
    /// Run a virtual machine with a config in APK
    RunApp { config: RunAppConfig },
    /// Run a virtual machine with Microdroid inside
    RunMicrodroid { config: RunMicrodroidConfig },
    /// Run a virtual machine
    Run { config: RunCustomVmConfig },
    /// List running virtual machines
    List,
    /// Print information about virtual machine support
    Info,
    /// Create a new empty partition
    CreatePartition { path, size, partition_type },
    /// Creates or update the idsig file
    CreateIdsig { apk, path },
    /// Connect to the serial console of a VM
    Console { cid: Option<i32> },
}
```

常见操作：

```shell
# Run Microdroid with default configuration
adb shell /apex/com.android.virt/bin/vm run-microdroid

# Run a protected Microdroid VM
adb shell /apex/com.android.virt/bin/vm run-microdroid --protected

# Run with custom memory and CPU topology
adb shell /apex/com.android.virt/bin/vm run-microdroid \
    --mem 512 --cpu-topology match_host

# List running VMs
adb shell /apex/com.android.virt/bin/vm list

# Get VM support information
adb shell /apex/com.android.virt/bin/vm info
```

### 56.6.8 虚拟机配置类型

支持两种配置类型：

**AppConfig** —— 用于运行 APK 中的负载：

```rust
VirtualMachineConfig::AppConfig(VirtualMachineAppConfig {
    name: "VmRunApp".to_string(),
    apk: apk_fd.into(),
    idsig: idsig_fd.into(),
    instanceImage: open_parcel_file(&instance, true)?.into(),
    instanceId: instance_id,
    payload: Payload::PayloadConfig(VirtualMachinePayloadConfig {
        payloadBinaryName: "MyPayload.so".to_string(),
        extraApks: vec![],
    }),
    debugLevel: DebugLevel::FULL,
    protectedVm: true,
    memoryMib: 256,
    cpuOptions: CpuOptions { cpuTopology: CpuTopology::MatchHost(true) },
    osName: "microdroid".to_string(),
    hugePages: false,
    // ...
})
```

**RawConfig** —— 用于通过 JSON 文件运行自定义虚拟机配置：

```rust
let config_file = File::open(&config_path)?;
let vm_config = VmConfig::load(&config_file)?.to_parcelable()?;
VirtualMachineConfig::RawConfig(vm_config)
```

### 56.6.9 composd：可信编译服务

`composd` 服务负责编排虚拟机内 ART 工件的可信编译。来自 `packages/modules/Virtualization/android/composd/src/composd_main.rs`：

```rust
fn try_main() -> Result<()> {
    // ...
    let virtmgr = vmclient::VirtualizationService::new()
        .context("Failed to spawn VirtualizationService")?;
    let virtualization_service = virtmgr.connect()
        .context("Failed to connect to VirtualizationService")?;

    let instance_manager = Arc::new(InstanceManager::new(virtualization_service));
    let composd_service = service::new_binder(instance_manager);
    register_lazy_service("android.system.composd", composd_service.as_binder())
        .context("Registering composd service")?;
    // ...
}
```

composd 架构：

```mermaid
graph LR
    subgraph "Host Android"
        COMPOSD["composd"]
        IM["InstanceManager"]
        IS["InstanceStarter"]
    end

    subgraph "CompOS VM"
        COMPOS["CompOS Service"]
        ODREFRESH["odrefresh"]
        DEX2OAT["dex2oat"]
    end

    COMPOSD --> IM
    IM --> IS
    IS -->|"create VM"| COMPOS
    COMPOS --> ODREFRESH
    COMPOS --> DEX2OAT
```

composd 利用虚拟机在可信环境中运行 dex2oat 编译，确保编译后的工件未被篡改。输出使用从虚拟机 DICE 链派生的密钥进行签名。

### 56.6.10 关机协议

虚拟机关机遵循 `packages/modules/Virtualization/docs/shutdown.md` 中定义的优雅协议：

```mermaid
sequenceDiagram
    participant Host as VM Owner
    participant VS as VirtualizationService
    participant Agent as Guest Agent
    participant Init as init
    participant MM as microdroid_manager
    participant Payload as Payload

    Host->>VS: VirtualMachine.stop()
    VS->>Agent: IGuestAgent.shutdown()
    Agent->>Init: Set sys.powerctl = "shutdown"

    Init->>Init: Start reboot sequence (2s timeout)
    Init->>MM: SIGTERM
    Init->>Payload: SIGTERM (via process group)

    alt Payload handles SIGTERM
        Payload->>Payload: Clean up
        Payload-->>MM: Exit
    else Timeout (2 seconds)
        Init->>MM: SIGKILL
    end

    Init->>Init: All processes done
    Init->>Init: Power down

    Note over Host,VS: If no guest agent or 5s timeout
    VS->>VS: SIGKILL to crosvm process
```

优雅关机超时层级：

1. **负载** 收到 SIGTERM，应尽快清理
2. **init** 等待 2 秒（`ro.build.shutdown_timeout`）后发送 SIGKILL
3. **VirtualizationService** 调用客户代理后等待 5 秒，然后直接杀死 crosvm 进程

### 56.6.11 Service VM

Service VM 是一种用于远程密钥预置的专用虚拟机。来自 `packages/modules/Virtualization/guest/service_vm/README.md`：

> Service VM 是一种轻量级裸机虚拟机，专门设计用于为其他虚拟机运行各种服务。

关键特性：

- 同一时间只运行一个实例
- 实例 ID 在更新后保持不变
- 通过 `libvmbase` 与 pvmfw 共享公共代码
- 通过 virtio-vsock 处理 CBOR 编码的请求

```mermaid
graph TB
    subgraph "Service VM"
        SVM["Service VM (bare-metal)"]
        RKP_SVC["RKP Service"]
    end

    subgraph "Host"
        VS["VirtualizationService"]
        SVM_MGR["ServiceVmManager"]
    end

    subgraph "Client pVM"
        CLIENT["pVM Payload"]
    end

    CLIENT -->|"attestation request"| VS
    VS --> SVM_MGR
    SVM_MGR -->|"manage lifecycle"| SVM
    VS -->|"CBOR request via vsock"| RKP_SVC
    RKP_SVC -->|"CBOR response"| VS
    VS -->|"certificate"| CLIENT
```

### 56.6.12 实例 ID 与 CID 管理

每个虚拟机获得两个标识符：

- **实例 ID** —— 一个 64 字节的随机标识符，在虚拟机重启后保持不变。它存储于文件中，并入 DICE 推导以保持秘密的一致性。
- **CID** —— 一个 32 位的 vsock 上下文 ID，从 2048-65535 范围内分配。用于主机与客户机之间的通信。

来自 `packages/modules/Virtualization/android/vm/src/run.rs` 的实例 ID 分配：

```rust
let instance_id = {
    let id_file = config.instance_id;
    if id_file.exists() {
        let mut id = [0u8; 64];
        let mut instance_id_file = File::open(id_file)?;
        instance_id_file.read_exact(&mut id)?;
        id
    } else {
        let id = service.allocateInstanceId()
            .context("Failed to allocate instance_id")?;
        let mut instance_id_file = File::create(id_file)?;
        instance_id_file.write_all(&id)?;
        id
    }
};
```

### 56.6.13 Tombstone 收集

VirtualizationService 运行一个 tombstone 接收器，监听虚拟机通过 vsock 发送的崩溃转储。接收器端口由 AIDL 接口定义：

```rust
use virtualmachineservice::IVirtualMachineService::VM_TOMBSTONES_SERVICE_PORT;
```

虚拟机崩溃时，客户机内的 tombstoned 客户端将崩溃转储发送到主机，主机使用标准 Android tombstone 基础设施进行存储。
## 56.7 硬件能力（Hardware Capabilities）

### 56.7.1 IVmCapabilitiesService HAL

`IVmCapabilitiesService` HAL 使得厂商特定的能力（vendor-specific capabilities）可以被授予给虚拟机（VMs）。它定义在 `hardware/interfaces/virtualization/capabilities_service/aidl/android/hardware/virtualization/capabilities/IVmCapabilitiesService.aidl`：

```java
@VintfStability
interface IVmCapabilitiesService {
    /**
     * Grant access for the VM represented by the given vm_fd to the given
     * vendor-owned tee services. The names in |vendorTeeServices| must match
     * the ones defined in the tee_service_contexts files.
     */
    void grantAccessToVendorTeeServices(
            in ParcelFileDescriptor vmFd, in String[] vendorTeeServices);
}
```

如 `hardware/interfaces/virtualization/capabilities_service/README.md` 所述：

> IVmCapabilitiesService HAL 用于向受保护虚拟机（pVM）授予发出厂商特定 SMC（安全监控器调用，SMC）的能力。

### 56.7.2 实现结构（Implementation Structure）

该 HAL 有三种实现：

```
hardware/interfaces/virtualization/capabilities_service/
    aidl/        # Interface definition
    default/     # Reference implementation for partners
    noop/        # No-op implementation for Cuttlefish/testing
    vts/         # VTS (Vendor Test Suite) tests
```

**默认实现（Default implementation）** 位于 `hardware/interfaces/virtualization/capabilities_service/default/src/aidl.rs`：

```rust
pub struct VmCapabilitiesService {}

impl IVmCapabilitiesService for VmCapabilitiesService {
    fn grantAccessToVendorTeeServices(
        &self,
        vm_fd: &ParcelFileDescriptor,
        tee_services: &[String]
    ) -> binder::Result<()> {
        info!("received {vm_fd:?} {tee_services:?}");
        // TODO(b/360102915): implement
        Ok(())
    }
}
```

**空操作实现（No-op implementation）** 位于 `hardware/interfaces/virtualization/capabilities_service/noop/src/aidl.rs`：

```rust
pub struct NoOpVmCapabilitiesService {}

impl IVmCapabilitiesService for NoOpVmCapabilitiesService {
    fn grantAccessToVendorTeeServices(
        &self,
        vm_fd: &ParcelFileDescriptor,
        tee_services: &[String]
    ) -> binder::Result<()> {
        info!("received {vm_fd:?} {tee_services:?}");
        Ok(())
    }
}
```

### 56.7.3 服务注册（Service Registration）

默认服务从 `hardware/interfaces/virtualization/capabilities_service/default/src/main.rs` 注册为惰性 Binder 服务：

```rust
const SERVICE_NAME: &str =
    "android.hardware.virtualization.capabilities.IVmCapabilitiesService/default";

fn try_main() -> Result<()> {
    android_logger::init_once(
        android_logger::Config::default()
            .with_tag("IVmCapabilitiesService")
            .with_max_level(LevelFilter::Info)
            .with_log_buffer(android_logger::LogId::System),
    );

    ProcessState::start_thread_pool();
    let service_impl = VmCapabilitiesService::init();
    let service = BnVmCapabilitiesService::new_binder(
        service_impl, BinderFeatures::default()
    );
    register_lazy_service(SERVICE_NAME, service.as_binder())
        .with_context(|| format!("failed to register {SERVICE_NAME}"))?;
    ProcessState::join_thread_pool();
    bail!("thread pool unexpectedly ended");
}
```

### 56.7.4 TEE 服务访问流程（TEE Service Access Flow）

能力授予流程允许虚拟机发出厂商特定的 SMC（安全监控器调用）指令，以与可信执行环境（Trusted Execution Environment，TEE）通信：

```mermaid
sequenceDiagram
    participant App as Android App
    participant VS as VirtualizationService
    participant CAPS as IVmCapabilitiesService
    participant pKVM as pKVM
    participant TEE as Vendor TEE

    App->>VS: createVm(config with tee_services)
    VS->>VS: Create VM, get vm_fd

    VS->>CAPS: grantAccessToVendorTeeServices(vm_fd, services)
    CAPS->>pKVM: Configure SMC filtering for VM

    Note over App,TEE: VM is now running

    App->>VS: (VM makes SMC call)
    pKVM->>pKVM: Check SMC filter
    alt Allowed
        pKVM->>TEE: Forward SMC
        TEE-->>pKVM: SMC response
    else Denied
        pKVM-->>App: Inject fault
    end
```

### 56.7.5 设备分配（Device Assignment）

AVF 支持使用 VFIO 平台（VFIO-platform）进行硬件设备分配。这使得虚拟机可以在没有宿主机干预的情况下直接访问物理硬件设备。

来自 `packages/modules/Virtualization/docs/device_assignment.md`：

> 设备分配允许虚拟机在没有宿主机/系统管理程序干预的情况下直接访问硬件。AVF 使用 `vfio-platform` 进行设备分配，且需要宿主机内核支持。

设备分配流程需要：

1. 一个描述可分配设备的虚拟机 DTBO
2. 具有 IOMMU 引用的物理设备节点
3. VFIO 平台内核驱动支持

`vm` CLI 通过 `--devices` 标志支持设备分配：

```shell
adb shell /apex/com.android.virt/bin/vm run-microdroid \
    --devices /sys/bus/platform/devices/example-device
```

设备存在性由 `vm info` 命令检查：

```rust
if Path::new("/dev/vfio/vfio").exists() {
    println!("/dev/vfio/vfio exists.");
}
if Path::new("/sys/bus/platform/drivers/vfio-platform").exists() {
    println!("VFIO-platform is supported.");
}
```

### 56.7.6 管理程序属性（Hypervisor Properties）

AVF 通过系统属性查询管理程序（hypervisor）能力，由 `hypervisor_props` 库管理：

```rust
let non_protected_vm_supported = hypervisor_props::is_vm_supported()?;
let protected_vm_supported = hypervisor_props::is_protected_vm_supported()?;
if let Some(version) = hypervisor_props::version()? {
    println!("Hypervisor version: {version}");
}
```

关键系统属性：

- `ro.boot.hypervisor.vm.supported` —— 是否支持非保护虚拟机
- `ro.boot.hypervisor.protected_vm.supported` —— 是否支持 pVM
- `ro.boot.hypervisor.version` —— 管理程序版本字符串
- `hypervisor.pvmfw.path` —— pvmfw 二进制文件的覆盖路径

---
## 56.8 回滚保护（Rollback Protection）

### 56.8.1 概述

回滚保护（Rollback Protection）可防止攻击者运行旧版本且存在漏洞的 VM 载荷，并访问已预置给新版本的机密信息。pvmfw 根据虚拟机类型和平台能力，实现了多种回滚保护策略。

来自 `packages/modules/Virtualization/guest/pvmfw/src/rollback.rs`：

```rust
pub fn perform_rollback_protection(
    fdt: &Fdt,
    verified_boot_data: &VerifiedBootData,
    dice_inputs: &PartialInputs,
    cdi_seal: &[u8],
) -> Result<(bool, Hidden, bool), RebootReason> {
    let instance_hash = dice_inputs.instance_hash;
    if let Some(fixed) = get_fixed_rollback_protection(verified_boot_data) {
        perform_fixed_rollback_protection(verified_boot_data, fixed)?;
        Ok((false, instance_hash.unwrap(), false))
    } else if (should_defer_rollback_protection(fdt)?
        && verified_boot_data.has_capability(Capability::SecretkeeperProtection))
        || verified_boot_data.has_capability(Capability::TrustySecurityVm)
    {
        perform_deferred_rollback_protection(verified_boot_data)?;
        Ok((false, instance_hash.unwrap(), true))
    } else if cfg!(feature = "instance-img") {
        perform_legacy_rollback_protection(fdt, dice_inputs, cdi_seal, instance_hash)
    } else {
        force_new_instance()
    }
}
```

### 56.8.2 回滚保护策略

```mermaid
graph TB
    START["perform_rollback_protection()"] --> CHECK_FIXED{"Is well-known VM?\n(RKP VM, Trusty)"}
    CHECK_FIXED -->|Yes| FIXED["Fixed RBP:\nMatch exact rollback index\nor kernel hash"]
    CHECK_FIXED -->|No| CHECK_DEFER{"Can defer RBP?\n(Secretkeeper capable)"}
    CHECK_DEFER -->|Yes| DEFER["Deferred RBP:\nGuest handles own protection\nvia Secretkeeper"]
    CHECK_DEFER -->|No| CHECK_INSTANCE{"instance-img\nfeature enabled?"}
    CHECK_INSTANCE -->|Yes| LEGACY["Legacy RBP:\nUse instance.img\nblock device"]
    CHECK_INSTANCE -->|No| NEW["Force new instance:\nRandom salt each boot"]

    FIXED --> DONE["Return salt + status"]
    DEFER --> DONE
    LEGACY --> DONE
    NEW --> DONE
```

**固定回滚保护（Fixed Rollback Protection）** ——针对具有特定标识的已知系统虚拟机：

```rust
enum FixedRollbackCriterion {
    /// Image must match the exact kernel hash.
    KernelHash { digest: Digest },
    /// Image must match the exact rollback index and public key.
    RollbackIndexPublicKey { index: u64, public_key: &'static [u8] },
    /// Reserved name not supported on this platform.
    Reserved { name: &'static str },
}
```

RKP VM 使用回滚索引（rollback index）+ 公钥验证：

```rust
match verified_boot_data.name.as_deref()? {
    VerifiedBootData::RKP_VM_NAME =>
        Some(FixedRollbackCriterion::RollbackIndexPublicKey {
            index: service_vm_version::VERSION,
            public_key: PUBLIC_KEY,
        }),
    VerifiedBootData::DESKTOP_TRUSTY_VM_NAME => {
        // Platform-specific: kernel hash verification
    }
    _ => None,
}
```

**延迟回滚保护（Deferred Rollback Protection）** ——客户机通过 Secretkeeper 自行处理回滚保护。pvmfw 仅验证回滚索引为正数：

```rust
fn perform_deferred_rollback_protection(
    verified_boot_data: &VerifiedBootData,
) -> Result<(), RebootReason> {
    info!("Deferring rollback protection");
    if verified_boot_data.rollback_index == 0 {
        error!("Expected positive rollback_index, found 0");
        Err(RebootReason::InvalidPayload)
    } else {
        Ok(())
    }
}
```

**传统回滚保护（Legacy Rollback Protection）** ——使用 instance.img 块设备存储记录的 DICE 测量值。在后续启动时，pvmfw 将当前测量值与记录条目进行比较：

```rust
fn ensure_dice_measurements_match_entry(
    dice_inputs: &PartialInputs,
    entry: &EntryBody,
) -> Result<(), InstanceError> {
    if entry.code_hash != dice_inputs.code_hash {
        Err(InstanceError::RecordedCodeHashMismatch)
    } else if entry.auth_hash != dice_inputs.auth_hash {
        Err(InstanceError::RecordedAuthHashMismatch)
    } else if entry.mode() != dice_inputs.mode {
        Err(InstanceError::RecordedDiceModeMismatch)
    } else {
        Ok(())
    }
}
```

---
## 56.9 配置数据深度解析

### 56.9.1 配置解析器实现

位于 `packages/modules/Virtualization/guest/pvmfw/src/config/mod.rs` 的 pvmfw 配置解析器，对引导加载程序附加的配置数据进行严格验证：

```rust
impl Header {
    const MAGIC: u32 = u32::from_ne_bytes(*b"pvmf");
    const VERSION_1_0: Version = Version { major: 1, minor: 0 };
    const VERSION_1_1: Version = Version { major: 1, minor: 1 };
    const VERSION_1_2: Version = Version { major: 1, minor: 2 };
    const VERSION_1_3: Version = Version { major: 1, minor: 3 };
    const VERSION_1_4: Version = Version { major: 1, minor: 4 };
}
```

该解析器验证以下内容：

1. 魔术数字（`0x666d7670` = 小端序下的 "pvmf"）
2. 版本兼容性
3. 总大小是否适合预留区域
4. 所有条目偏移量和大小是否在范围内
5. 条目是否按顺序排列（无重叠）

### 56.9.2 条目类型

配置条目定义为一个带计数哨兵的枚举：

```rust
#[derive(Clone, Copy, Debug)]
pub enum Entry {
    DiceHandover,    // Entry 0: DICE chain (mandatory)
    DebugPolicy,     // Entry 1: Debug policy DTBO (optional)
    VmDtbo,          // Entry 2: Device assignment DTBO (v1.1)
    VmBaseDtbo,      // Entry 3: VM reference DT (v1.2)
    ReservedMem,     // Entry 4: Reserved memory (v1.3)
    ExtraRollback,   // Entry 5: Extra rollback info (v1.4)
    TrustedKeys,     // Entry 6: Trusted keys (defined, not yet versioned)
    _VARIANT_COUNT,  // Sentinel for counting
}
```

main 接收的条目结构：

```rust
#[derive(Default)]
pub struct Entries<'a> {
    pub dice_handover: Option<&'a mut [u8]>,  // Mutable: will be zeroized
    pub debug_policy: Option<&'a [u8]>,        // Read-only
    pub vm_dtbo: Option<&'a mut [u8]>,         // Mutable: DTBO processing
    pub vm_ref_dt: Option<&'a [u8]>,           // Read-only
    pub reserved_mem: Option<&'a mut [u8]>,    // Mutable: will be zeroized
}
```

请注意细致的所有权管理：对于包含机密信息（DICE 移交、预留内存）的条目使用可变引用，以便使用后归零。对于仅需检查的条目则使用只读引用。

### 56.9.3 版本协商

解析器通过将未知次版本视为已知的最新版本，实现前向兼容：

```rust
pub fn entry_count(&self) -> Result<usize> {
    let last_entry = match self.version {
        Self::VERSION_1_0 => Entry::DebugPolicy,
        Self::VERSION_1_1 => Entry::VmDtbo,
        Self::VERSION_1_2 => Entry::VmBaseDtbo,
        Self::VERSION_1_3 => Entry::ReservedMem,
        Self::VERSION_1_4 => Entry::ExtraRollback,
        v @ Version { major: 1, .. } => {
            const LATEST: Version = Header::VERSION_1_4;
            warn!("Parsing unknown config data version {v} as version {LATEST}");
            return Ok(Entry::COUNT);
        }
        v => return Err(Error::UnsupportedVersion(v)),
    };
    Ok(last_entry as usize + 1)
}
```

这意味着，未知的 1.x 次版本配置会被解析为已知的最新版本（当前为 1.4），超出已知集合的新条目会被静默忽略。主版本变更（2.x）会被拒绝。

### 56.9.4 错误处理

配置模块为每种故障模式定义了精确的错误变体：

```rust
pub enum Error {
    BufferTooSmall,
    HeaderMisaligned,
    InvalidMagic,
    UnsupportedVersion(Version),
    InvalidSize(usize),
    MissingEntry(Entry),
    EntryOutOfBounds(Entry, Range<usize>, Range<usize>),
    EntryOutOfOrder,
}
```

每个错误都会生成清晰的诊断信息。`InvalidMagic` 错误具有特殊处理——它会触发旧的 DICE 移交路径，以实现与 Android T 的向后兼容：

```rust
match config::Config::new(data) {
    Ok(valid) => Some(Self::Config(valid)),
    Err(config::Error::InvalidMagic) if cfg!(feature = "compat-raw-dice-handover") => {
        warn!("Assuming the appended data to be a raw DICE handover");
        Some(Self::LegacyDiceHandover(&mut data[..DICE_CHAIN_SIZE]))
    }
    Err(e) => {
        error!("Invalid configuration data at {data_ptr:?}: {e}");
        None
    }
}
```

---
## 56.10 pvmfw 中的设备树处理

### 56.10.1 FDT 净化的处理

VMM 提供的设备树是不可信的，必须在使用前进行净化处理。pvmfw 采用基于模板的方法，从已知良好的 FDT 模板开始，并选择性地从不可信的 FDT 中复制经过验证的属性。

取自 `packages/modules/Virtualization/guest/pvmfw/src/fdt.rs`：

```rust
// Architecture-specific FDT templates
#[cfg(target_arch = "aarch64")]
const FDT_TEMPLATE: &Fdt = unsafe {
    Fdt::unchecked_from_slice(pvmfw_fdt_template::RAW)
};

#[cfg(target_arch = "x86_64")]
const FDT_TEMPLATE: &Fdt = unsafe {
    Fdt::unchecked_from_slice(pvmfw_fdt_template::RAW_X86_64)
};
```

FDT 验证会捕获以下几种错误情况：

```rust
pub enum FdtValidationError {
    /// Invalid CPU count.
    InvalidCpuCount(usize),
    /// Invalid VCpufreq Range.
    InvalidVcpufreq(u64, u64),
    /// Forbidden /avf/untrusted property.
    ForbiddenUntrustedProp(&'static CStr),
}
```

### 56.10.2 面向下一阶段的设备树修改

在净化处理之后，pvmfw 会修改 FDT，以将信息传递给 Guest 内核：

1. **DICE 链（DICE chain）** —— 添加为 `/reserved-memory/dice` 节点，其中包含
   `compatible = "google,open-dice"`

2. **KASLR 种子（KASLR seed）** —— 用于内核地址空间布局随机化的随机种子
3. **启动参数（Boot parameters）** —— 调试级别、实例状态
4. **保留内存（Reserved memory）** —— 机密数据区域
5. **设备分配信息（Device assignment info）** —— 如果配置了设备透传

保留内存 DICE 节点格式：

```
/ {
    reserved-memory {
        #address-cells = <0x02>;
        #size-cells = <0x02>;
        ranges;
        dice {
            compatible = "google,open-dice";
            no-map;
            reg = <0x0 0x7fe0000>, <0x0 0x1000>;
        };
    };
};
```

### 56.10.3 FDT 处的安全边界

FDT 代表了一个关键的安全边界。VMM 构建 FDT 来描述虚拟平台，但在受保护虚拟机（protected VM）威胁模型中，VMM 是不可信的。因此，pvmfw 必须：

- **绝不信任**：未经验证就信任来自不可信 FDT 的设备地址或大小
- **绝不信任**：未经边界检查就信任 CPU 数量或内存布局
- **验证**：对安全性至关重要的属性（如 DICE 链位置）格式是否正确

- **替换**：在将控制权移交给 Guest 内核之前，用净化后的版本替换不可信的 FDT

这就是为什么 pvmfw 从模板 FDT 开始，而不是直接修改 VMM 提供的 FDT——它确保 Guest 接收到的设备树只包含已知安全的内容。

---
## 56.11 vmbase：通用虚拟机基础库（Common VM Base Library）

### 56.11.1 用途

位于 `packages/modules/Virtualization/libs/libvmbase/` 的 `vmbase` 库为在 crosvm 虚拟机中运行的裸机 Rust 二进制程序提供共享的低层级基础设施。pvmfw 和服务虚拟机均基于 vmbase 构建。

摘自 vmbase 的 README：

> 此目录包含一个 Rust crate 和静态库，可用于编写 `no_std` Rust 二进制程序，以便在 crosvm（通过 VirtualizationService）下的 aarch64 虚拟机中运行，例如用作 pVM 固件、虚拟机引导加载程序或内核。

### 56.11.2 提供的基础设施

vmbase 提供：

- **入口点（Entry point）** —— 初始化具有恒等映射（identity mapping）的 MMU，启用缓存，准备镜像，并分配栈
- **异常向量表（Exception vector）** —— 调用用户定义的异常处理程序
- **UART 驱动** —— 通过 `println!` 在 MMIO 地址 `0x3f8` 处进行控制台日志输出
- **电源管理** —— 通过 PSCI 调用实现 `shutdown()` 和 `reboot()`
- **堆分配** —— 为 `no_std` 二进制程序提供可配置的堆
- **页表操作** —— 内存管理单元设置
- **PSCI 调用** —— 电源状态协调接口（Power State Coordination Interface）封装

### 56.11.3 源码组织

```
packages/modules/Virtualization/libs/libvmbase/
    arch/              # Architecture-specific code
    arch.rs            # Architecture abstraction
    bionic.rs          # Bionic compatibility shims
    bzimage.rs         # bzImage (Linux) boot support
    console.rs         # Console output
    entry.rs           # Entry point macros
    fdt/               # Flattened Device Tree support
    fdt.rs             # FDT utilities
    heap.rs            # Heap allocator
    layout.rs          # Memory layout definitions
    lib.rs             # Crate root
    linker.rs          # Linker support
    logger.rs          # Logging infrastructure
    memory/            # Memory management
    memory.rs          # Memory tracking
    mmu.rs             # Memory Management Unit
    power.rs           # PSCI power management
    rand.rs            # Random number generation
    uart.rs            # UART driver
    util.rs            # Utilities
    virtio/            # VirtIO device support
    virtio.rs          # VirtIO abstractions
```

### 56.11.4 使用 vmbase 构建自定义二进制程序

一个最小的 vmbase 二进制程序需要：

```rust
#![no_main]
#![no_std]

use vmbase::{logger, main};
use log::{info, LevelFilter};

main!(main);

pub fn main(arg0: u64, arg1: u64, arg2: u64, arg3: u64) {
    logger::init(LevelFilter::Info).unwrap();
    info!("Hello world");
}
```

构建系统结合使用 `rust_ffi_static` 和 `cc_binary` 规则，并配合自定义链接脚本：

```soong
rust_ffi_static {
    name: "libvmbase_example",
    defaults: ["vmbase_ffi_defaults"],
    crate_name: "vmbase_example",
    srcs: ["src/main.rs"],
    rustlibs: ["libvmbase"],
}
```

入口点宏通过以下步骤包装用户函数：

1. 控制台驱动初始化（UART 位于 `0x3f8`）
2. 栈设置
3. 返回时调用 PSCI `SYSTEM_OFF`

### 56.11.5 vmbase 中的内存管理

pvmfw 中的 `memory.rs` 模块使用 vmbase 的内存跟踪功能：

```rust
pub(crate) struct MemorySlices<'a> {
    pub fdt: &'a mut libfdt::Fdt,
    pub kernel: &'a [u8],
    pub ramdisk: Option<&'a [u8]>,
    pub preserved_memory: Option<&'a [u8]>,
    pub boot_params: Option<&'a mut bzimage::boot_params>,
}
```

内存区域以显式的只读或读写权限进行映射：

```rust
fn map_data_slice_mut<'a>(addr: usize, size: usize)
    -> Result<&'a mut [u8], MemoryTrackerError>
{
    let nonzero_size = size.try_into().map_err(|_| {
        error!("Invalid size specified for the range: {size:#x}");
        MemoryTrackerError::SizeTooSmall
    })?;
    map_data(addr, nonzero_size)?;
    let mut_slice = unsafe {
        slice::from_raw_parts_mut(addr as *mut u8, size)
    };
    Ok(mut_slice)
}

fn map_data_slice<'a>(addr: usize, size: usize)
    -> Result<&'a [u8], MemoryTrackerError>
{
    let nonzero_size = size.try_into().map_err(|e| {
        error!("Invalid size specified for the range: {e}");
        MemoryTrackerError::SizeTooSmall
    })?;
    map_rodata(addr, nonzero_size)?;
    let slice = unsafe {
        slice::from_raw_parts(addr as *const u8, size)
    };
    Ok(slice)
}
```

这种分离确保了代码区域（内核镜像）被映射为只读，而数据区域（FDT、ramdisk）则根据需要映射为读写。
## 56.12 设备分配详解

### 56.12.1 架构

设备分配（Device assignment，也称设备直通）允许虚拟机（VM）直接访问物理硬件设备，而数据路径无需宿主机/虚拟机监控器（host/hypervisor）介入。AVF 为此使用 VFIO-平台（VFIO-platform）。

来自 `packages/modules/Virtualization/docs/device_assignment.md`：

> 设备分配允许 VM 在没有宿主机/虚拟机监控器干预的情况下直接访问硬件。AVF 使用 `vfio-platform` 进行设备分配，且需要宿主机内核支持。

```mermaid
graph TB
    subgraph "Host"
        VFIO["VFIO-platform Driver"]
        IOMMU["Physical IOMMU"]
    end

    subgraph "pKVM"
        S2["Stage-2 Tables"]
        DA["Device Assignment\nValidation"]
    end

    subgraph "VM"
        GUEST_DRV["Guest Device Driver"]
    end

    subgraph "Hardware"
        DEV["Physical Device"]
    end

    GUEST_DRV -->|"MMIO access"| S2
    S2 -->|"direct"| DEV
    DEV -->|"DMA"| IOMMU
    IOMMU -->|"translated"| S2
    VFIO -->|"unbind from host"| DEV
    DA -->|"validate DTBO"| S2
```

### 56.12.2 VM DTBO 结构

虚拟机设备树覆盖层（Device Tree Blob Overlay，DTBO）描述了可分配设备。它包含两部分：

**可覆盖设备**（应用于 VM 设备树）：
```dts
// Devices visible to the VM
&{/} {
    my_device@12340000 {
        compatible = "vendor,my-device";
        reg = <0x0 0x12340000 0x0 0x1000>;
        interrupts = <0 42 4>;
    };
};
```

**物理设备描述**（不应用，用于验证）：
```dts
/host {
    // Physical IOMMU
    iommu@0 {
        #iommu-cells = <1>;
        android,pvmfw,token = <0x0 0x12345678>;
    };

    // Physical device
    phys_device@abcd0000 {
        reg = <0x0 0xabcd0000 0x0 0x1000>;
        iommus = <&iommu 0x1>;
        android,pvmfw,target = <&my_device>;
    };
};
```

### 56.12.3 pvmfw 设备分配验证

pvmfw 设备分配模块位于 `packages/modules/Virtualization/guest/pvmfw/src/device_assignment.rs`，它针对物理平台验证 DTBO：

```rust
pub enum DeviceAssignmentError {
    InvalidDtbo,
    InvalidSymbols,
    MalformedReg,
    MissingReg(u64, u64),
    ExtraReg(u64, u64),
    InvalidReg(u64),
    InvalidRegToken(u64, u64),
    InvalidRegSize(u64, u64),
    InvalidInterrupts,
    MalformedIommus,
    InvalidIommus,
    InvalidPhysIommu,
    InvalidPvIommu,
    TooManyPvIommu,
    DuplicatedIommuIds,
    DuplicatedPvIommuIds,
    UnsupportedPathFormat,
    // ... additional error variants
}
```

验证确保：

1. 物理寄存器地址与虚拟机监控器报告的一致
2. IOMMU 令牌（token）有效且一致
3. 设备节点引用有效的可覆盖目标
4. 不存在重复的 IOMMU 或设备条目

### 56.12.4 IOMMU 令牌验证

VM DTBO 中的每个 IOMMU 都携带一个令牌——一个由虚拟机监控器指定的 64 位值，用于唯一标识物理 IOMMU。pvmfw 根据虚拟机监控器报告的内容验证这些令牌：

```mermaid
sequenceDiagram
    participant ABL as Bootloader
    participant pKVM as pKVM
    participant PVMFW as pvmfw

    ABL->>pKVM: Provide VM DTBO with IOMMU tokens
    Note over ABL,pKVM: Tokens must be constant across boots

    pKVM->>PVMFW: Load pvmfw + config (includes VM DTBO)
    PVMFW->>pKVM: Query device IOMMU bindings
    pKVM-->>PVMFW: Physical IOMMU tokens

    PVMFW->>PVMFW: Validate DTBO tokens match pKVM tokens
    alt Tokens match
        PVMFW->>PVMFW: Apply DTBO to VM device tree
    else Tokens mismatch
        PVMFW->>PVMFW: Reject device assignment
    end
```

---
## 56.13 crosvm 中的异步 I/O

### 56.13.1 cros_async 运行时

crosvm 包含自己的异步运行时（`cros_async`），它提供了两个执行器后端：

- **io_uring** — 使用 Linux io_uring 实现高性能异步 I/O
- **epoll** — 回退到基于 epoll 的轮询

来自 `external/crosvm/ARCHITECTURE.md` 中的代码组织：

> `cros_async` — 用于 async/await 编程的运行时。该 crate 提供了一个基于 `io_uring` 的 `Future` 执行器和一个基于 `epoll` 的执行器。

执行器类型可以在虚拟机启动时配置：

```rust
if let Some(async_executor) = cfg.async_executor {
    cros_async::Executor::set_default_executor_kind(async_executor)
        .context("Failed to set the default async executor")?;
}
```

### 56.13.2 Virtio 队列处理

每个 virtio 设备的工作线程使用异步运行时进行队列处理。通用的模式（简化自架构文档）：

```rust
// Worker thread for a virtio device (conceptual)
async fn process_queue(
    queue: Queue,
    mem: GuestMemory,
    interrupt: Interrupt,
) -> Result<()> {
    loop {
        // Wait for the guest to submit descriptors
        let desc_chain = queue.next_async(&mem).await?;

        // Process the request
        let response = handle_request(&desc_chain, &mem)?;

        // Write response and signal completion
        queue.add_used(&mem, desc_chain.index, response.len());
        interrupt.signal_used_queue(queue.vector());
    }
}
```

### 56.13.3 VirtIO 传输

对于受保护的虚拟机，virtio 传输通过共享内存区域进行。客户机必须使用 pKVM 超级调用（hypercall）明确地与宿主机共享用于 virtio 环（ring）的内存：

```mermaid
graph LR
    subgraph "Guest Memory (Protected)"
        PRIV["Private Data"]
    end

    subgraph "Shared Memory"
        VRING["Virtio Rings\n(descriptor table,\navailable ring,\nused ring)"]
        BUFFERS["Data Buffers\n(for I/O)"]
    end

    subgraph "Host/crosvm"
        DEV["Device Backend"]
    end

    PRIV -.->|"Copy to shared"| BUFFERS
    VRING <-->|"MMIO trap"| DEV
    BUFFERS <-->|"DMA"| DEV
```

---
## 56.14 网络与显示支持

### 56.14.1 网络支持

AVF 通过 `vmnic` 和 `vmtethering` 服务为虚拟机（VM）提供可选的网络支持。网络功能由功能标志控制：

```rust
// From vm CLI configuration
#[cfg(network)]
#[arg(short, long)]
network_supported: bool,
```

启用后，虚拟机配置包含以下内容：

```rust
custom_config.networkSupported = config.common.network_supported();
```

网络栈使用 virtio-net 进行客户机-主机通信，并通过 `VmTethering` 服务在主机端处理 NAT/网络共享（NAT/tethering）。

### 56.14.2 显示支持

位于 `packages/modules/Virtualization/android/TerminalApp/` 的 `TerminalApp` 提供了一个终端界面，用于与虚拟机交互。显示转发使用注册在 VirtualizationService 中的 `display_service`：

```rust
pub struct VirtualizationServiceInternal {
    state: Arc<Mutex<GlobalState>>,
    display_service_set: Arc<Condvar>,
    // ...
}
```

---
## 56.15 使用图形加速运行 Linux

Android 的虚拟化框架（AVF，Android's Virtualization Framework）支持在虚拟机中运行完整的 Linux 发行版（Debian），并具备硬件加速图形能力。这提供了桌面级 Linux 体验——包括 GUI 应用程序、浏览器和开发工具——与 Android 应用在同一设备上并行运行。

### 56.15.1 架构概述

Linux 虚拟机栈整合了多个组件：

```mermaid
graph TB
    subgraph Android["Android Host"]
        TA["TerminalApp<br/>DisplayActivity"]
        SV["SurfaceView<br/>Display output"]
        IF["InputForwarder<br/>Touch/keyboard/mouse"]
        VMS["VmLauncherService<br/>VM lifecycle"]
        ADS["Android Display<br/>Backend (C++)"]

        TA --> SV
        TA --> IF
        TA --> VMS
        VMS --> ADS
    end

    subgraph VM["Linux Guest VM (Debian)"]
        KERN["Linux Kernel<br/>virtio drivers"]
        DESK["Desktop Environment<br/>GUI applications"]
        KERN --> DESK
    end

    subgraph crosvm["crosvm VMM"]
        VGPU["virtio-gpu<br/>gfxstream / 2D"]
        VINP["virtio-input<br/>evdev forwarding"]
        VNET["virtio-net<br/>Network"]
        VBLK["virtio-blk<br/>Root filesystem"]
    end

    SV <-->|"ANativeWindow<br/>surface buffer"| ADS
    ADS <-->|"ICrosvmAndroid<br/>DisplayService"| VGPU
    IF -->|"VirtualMachine<br/>sendKeyEvent()"| VINP
    KERN <--> VGPU
    KERN <--> VINP
    KERN <--> VNET
    KERN <--> VBLK
```

### 56.15.2 TerminalApp：Linux 虚拟机前端

位于 `packages/modules/Virtualization/android/TerminalApp/` 的 TerminalApp 是面向 Linux 虚拟机的 Android 侧用户界面。它管理完整的生命周期：

#### 虚拟机启动流程

```mermaid
sequenceDiagram
    participant User
    participant TA as TerminalApp
    participant VMS as VmLauncherService
    participant VMM as VirtualMachineManager
    participant CV as crosvm

    User->>TA: Open Terminal App
    TA->>VMS: startService(displayInfo)
    VMS->>VMS: Parse vm_config.json
    VMS->>VMS: Configure GPU (gfxstream or 2D)
    VMS->>VMM: create("debian", config)
    VMM->>CV: Launch crosvm with virtio devices
    CV-->>VMS: VM running
    VMS->>TA: VM_LAUNCHER_SERVICE_READY
    TA->>TA: Start DisplayActivity
    TA->>VMS: Connect display surface
    Note over TA,CV: Display output flows<br/>Guest → virtio-gpu → crosvm → Android Surface
```

```kotlin
// Source: packages/modules/Virtualization/android/TerminalApp/java/.../VmLauncherService.kt:67
// VmLauncherService manages VM lifecycle, GPU config, disk management
// Launches Debian VM with display, audio, input, and network
```

#### 显示配置

虚拟机显示适配 Android 设备的屏幕：

```kotlin
// Source: packages/modules/Virtualization/android/TerminalApp/java/.../VmLauncherService.kt:622
data class DisplayInfo(
    val width: Int,      // Device display width
    val height: Int,     // Device display height
    val dpi: Int,        // Pixel density
    val refreshRate: Int // Display refresh rate
) : Parcelable
```

### 56.15.3 图形加速模式

Linux 虚拟机支持两种 GPU 渲染模式：

| 模式 | 后端 | 渲染方式 | 性能 | 应用场景 |
|---|---|---|---|---|
| **Gfxstream** | `gfxstream` | 通过 Vulkan 使用宿主机 GPU | 接近原生 | 支持 GPU 的设备 |
| **Lavapipe** | `2d` | 软件渲染（基于 CPU） | 较慢但通用 | 回退 / 测试 |

#### Gfxstream 配置

当硬件 GPU 加速可用时，虚拟机使用 gfxstream 将 Vulkan 命令从客户机转发到宿主机 GPU：

```kotlin
// Source: packages/modules/Virtualization/android/TerminalApp/java/.../VmLauncherService.kt:355
if (isGfxstreamEnabled()) {
    builder.setGpuConfig(
        GpuConfig.Builder()
            .setBackend("gfxstream")
            .setRendererUseSurfaceless(true)
            .setRendererUseVulkan(true)
            .setContextTypes(arrayOf("gfxstream-vulkan", "gfxstream-composer"))
            .setRendererFeatures("VulkanDisableCoherentMemoryAndEmulate:enabled")
            .build()
    )
}
```

GPU 配置支持以下参数：

```java
// Source: packages/modules/Virtualization/.../VirtualMachineCustomImageConfig.java:911
class GpuConfig {
    String backend;           // "gfxstream" or "2d"
    String[] contextTypes;    // ["gfxstream-vulkan", "gfxstream-composer"]
    boolean rendererUseEgl;
    boolean rendererUseGles;
    boolean rendererUseSurfaceless;
    boolean rendererUseVulkan;
    String rendererFeatures;  // Feature flags
    String pciAddress;        // GPU PCI address
}
```

#### 图形加速选择

`GraphicsManager` 允许用户在硬件渲染和软件渲染之间选择：

```kotlin
// Source: packages/modules/Virtualization/android/TerminalApp/java/.../GraphicsManager.kt
// Checks R.bool.gfxstream_supported (default: false, overridable per device)
// Persists selection in SharedPreferences
```

设备制造商通过覆盖资源来启用 gfxstream：

```xml
<!-- Source: packages/modules/Virtualization/android/TerminalApp/res/values/config.xml:20 -->
<bool name="gfxstream_supported">false</bool>
<!-- Device overlay sets to true when host GPU supports gfxstream -->
```

### 56.15.4 显示转发管线

显示管线将 Linux 客户机的帧缓冲区桥接到 Android 的 `SurfaceView`：

```mermaid
graph LR
    subgraph Guest["Linux Guest"]
        MESA["Mesa / virtio-gpu<br/>DRM driver"]
    end

    subgraph crosvm["crosvm"]
        VGPU["virtio-gpu device"]
        ADB["Android Display<br/>Backend"]
    end

    subgraph Android["Android"]
        ANW["ANativeWindow"]
        SC["SurfaceControl"]
        SF["SurfaceFlinger"]
        SCREEN["Screen"]
    end

    MESA -->|"virtio-gpu<br/>commands"| VGPU
    VGPU -->|"Render to<br/>surface"| ADB
    ADB -->|"Lock buffer<br/>draw pixels<br/>post buffer"| ANW
    ANW --> SC
    SC --> SF
    SF --> SCREEN
```

#### ICrosvmAndroidDisplayService AIDL

crosvm GPU 后端通过 Binder 接口与 Android 通信：

```java
// Source: packages/modules/Virtualization/libs/android_display_backend/aidl/
//         android/crosvm/ICrosvmAndroidDisplayService.aidl
interface ICrosvmAndroidDisplayService {
    void setSurface(in Surface surface, boolean forCursor);
    void removeSurface(boolean forCursor);
    void setCursorStream(in ParcelFileDescriptor stream);
    void saveFrameForSurface(boolean forCursor);
    void drawSavedFrameForSurface(boolean forCursor);
}
```

显示后端管理两个 Surface——**MAIN** 用于桌面，**CURSOR** 用于鼠标指针：

```kotlin
// Source: packages/modules/Virtualization/android/TerminalApp/java/.../DisplayProvider.kt
// Manages Surface lifecycle for MAIN and CURSOR
// Cursor position streamed via socket (8-byte x,y coordinates per update)
```

#### Android 显示后端（C++）

原生后端与 Android 的图形栈交互：

```cpp
// Source: packages/modules/Virtualization/libs/android_display_backend/
//         crosvm_android_display_client.cpp:81
class AndroidDisplaySurface {
    // Lock ANativeWindow buffer for GPU rendering
    // Post rendered frame via SurfaceControl
    // Direct AHardwareBuffer sharing for zero-copy display
    // Pixel format: HAL_PIXEL_FORMAT_BGRA_8888
};
```

### 56.15.5 输入转发

Android 输入事件（触摸、键盘、鼠标、触控板）作为 evdev 事件转发到 Linux 客户机：

#### 按键码转换

```kotlin
// Source: packages/modules/Virtualization/android/TerminalApp/java/
//         .../DisplaySurfaceView.kt:37-110
// 60+ Android key codes mapped to Linux evdev scan codes:
//   KEYCODE_A     → 0x1E (KEY_A)
//   KEYCODE_ENTER → 0x1C (KEY_ENTER)
//   KEYCODE_ESC   → 0x01 (KEY_ESC)
//   KEYCODE_TAB   → 0x0F (KEY_TAB)
// Special handling for SHIFT+key combinations
```

#### 输入模式检测

`InputForwarder` 自动适配输入设备：

```kotlin
// Source: packages/modules/Virtualization/android/TerminalApp/java/
//         .../InputForwarder.kt:111-137
// Detects physical keyboard → enables mouse pointer capture
// Touch-only → touch events scaled to VM display dimensions
// Trackpad → separate mouse input path
```

触摸坐标从 Android SurfaceView 的尺寸缩放为虚拟机配置的显示分辨率。

### 56.15.6 Debian 虚拟机配置

Linux 虚拟机通过一个 JSON 文件配置，该文件映射到 `VirtualMachineCustomImageConfig`：

```json
// Source: packages/modules/Virtualization/build/debian/vm_config.json
{
    "name": "debian",
    "kernel": "$PAYLOAD_DIR/vmlinuz",
    "initrd": "$PAYLOAD_DIR/initrd.img",
    "disks": [
        { "image": "$PAYLOAD_DIR/root_part", "writable": true, "partitions": [...] }
    ],
    "cpu_topology": "match_host",
    "memory_mib": 4096,
    "network": true,
    "auto_memory_balloon": true,
    "gpu": { "backend": "2d" },
    "protected": false,
    "debuggable": true,
    "input": {
        "keyboard": true,
        "mouse": true,
        "multi_touch": true,
        "trackpad": true,
        "switches": true
    }
}
```

#### Debian 镜像构建

构建系统从零开始创建 Debian 虚拟机镜像：

```
packages/modules/Virtualization/build/debian/
├── build.sh                 # Main build script
├── build_custom_kernel.sh   # Custom kernel build
├── fai/                     # FAI (Fully Automatic Installation) configs
│   └── config/              # Debian Bookworm/Trixie profiles
├── localdebs/               # Custom .deb packages
├── ttyd/                    # Terminal-over-web support
└── vm_config.json           # VM configuration template
```

支持的架构：**amd64**、**arm64**、**ppc64el**、**riscv64**

生成的镜像包含 Linux 内核、initrd 和带有 Debian 用户空间的可写根分区。虚拟机使用 `cpu_topology: "match_host"` 将设备的实际 CPU 拓扑暴露给客户机。

### 56.15.7 功能标志

Linux 虚拟机 GUI 支持由 aconfig 功能标志控制：

```
// Source: packages/modules/Virtualization/build/avf_flags.aconfig:14-18
flag {
    name: "terminal_gui_support"
    namespace: "virtualization"
    description: "Enable GUI display feature in terminal app"
}
```

```
// Source: packages/modules/Virtualization/build/avf_flags.aconfig:22-27
flag {
    name: "terminal_storage_balloon"
    namespace: "virtualization"
    description: "Enable storage ballooning for sparse disk support"
}
```

当 `terminal_gui_support` 被禁用时，TerminalApp 会回退到纯文本终端（通过 WebView 使用 ttyd），而不是完整的图形显示。

### 56.15.8 Virtio GPU 能力

crosvm 的 virtio-gpu 实现支持多组能力集，这些能力集决定了客户机 GPU 驱动的通信方式：

```rust
// Source: external/crosvm/devices/src/virtio/gpu/protocol.rs:423
VIRTIO_GPU_CAPSET_CROSS_DOMAIN = 0x5  // Cross-domain buffer sharing
```

| 能力 | 用途 |
|---|---|
| VIRGL | Virgl3D——OpenGL 命令转发 |
| GFXSTREAM | Gfxstream——Vulkan/GLES 命令转发 |
| CROSS_DOMAIN | 跨域缓冲区共享（宿主机 ↔ 客户机） |

virtio-gpu 设备上的功能标志：

| 特性 | 描述 |
|---|---|
| `RESOURCE_BLOB` | Blob 内存资源（零拷贝缓冲区） |
| `FENCE_PASSING` | 同步栅栏转发 |
| `CONTEXT_INIT` | 带能力选择的上下文初始化 |
| `RESOURCE_UUID` | 基于 UUID 的缓冲区标识 |

跨域能力支持 Android 宿主机与 Linux 客户机之间直接共享 AHardwareBuffer，使得客户机的显示输出能够在 Android 的 SurfaceFlinger 合成中显示，而无需额外的拷贝操作。

### 56.15.9 使用场景

#### Android 设备上的桌面 Linux

主要使用场景是在 Android 平板和折叠屏设备上运行完整的 Linux 桌面环境。开发者可以同时使用熟悉的 Linux 工具（VS Code、终端、编译器）和 Android 应用：

```mermaid
graph LR
    subgraph Device["Android Device"]
        ANDROID["Android Apps<br/>(Play Store, Settings)"]
        LINUX["Linux VM<br/>(Debian Desktop, VS Code,<br/>Terminal, Browser)"]
        ANDROID -.->|"Shared network"| LINUX
    end
```

#### 开发环境

在 Android 硬件上运行原生 Linux 开发工具，无需双启动或外部设备——编译器、IDE、容器运行时和数据库在隔离的虚拟机中运行，通过 gfxstream GPU 加速获得接近原生的性能。

#### 安全隔离

Linux 虚拟机在 pKVM 的阶段2页表保护下运行（参见第56.2节），确保受损的客户机无法访问 Android 的内存，反之亦然。这提供了比容器更强的隔离性。

---
## 56.16 安全性分析

### 56.16.1 信任边界

AVF 在组件之间定义了清晰的信任边界：

```mermaid
graph TB
    subgraph "Fully Trusted"
        HW["Device Hardware"]
        ROM["ROM / UDS"]
        PKVM["pKVM Hypervisor"]
        PVMFW["pvmfw"]
    end

    subgraph "Partially Trusted (after attestation)"
        GUEST_KERNEL["Microdroid Kernel"]
        GUEST_OS["Microdroid OS"]
        PAYLOAD["VM Payload"]
    end

    subgraph "Untrusted"
        HOST_KERNEL["Host Linux Kernel"]
        CROSVM_HOST["crosvm"]
        HOST_APPS["Host Applications"]
    end

    ROM -->|"DICE chain"| PKVM
    PKVM -->|"loads & protects"| PVMFW
    PVMFW -->|"verifies"| GUEST_KERNEL
    GUEST_KERNEL --> GUEST_OS
    GUEST_OS --> PAYLOAD

    HOST_KERNEL -.->|"cannot access\nguest memory"| GUEST_KERNEL
    CROSVM_HOST -.->|"cannot access\nguest secrets"| PVMFW
```

### 56.16.2 攻击面分析

**宿主机到访客（Guest）的攻击（由 pKVM 缓解）：**

- 直接内存访问：通过 Stage-2 页表阻止
- DMA 攻击：通过 IOMMU 和 MMIO 防护阻止
- 侧信道攻击：通过缓存/TLB 隔离部分缓解

**虚拟机监视器（VMM）到访客的攻击（由 pvmfw 缓解）：**

- 恶意设备树：由 pvmfw 使用模板 FDT 进行清理
- 伪造设备：MMIO 防护限制可访问的设备
- 回滚攻击：多重 RBP 策略防止密钥复用

**访客到宿主机的攻击（由 crosvm 沙箱缓解）：**

- 设备逃逸：采用 seccomp + 命名空间的每进程设备隔离
- Virtio 攻击：每个设备拥有最小化的系统调用白名单
- 资源耗尽：内存限制、CPU 配额

### 56.16.3 Rust 安全性保证

pvmfw 和 crosvm 均使用 Rust 编写，提供：

- **内存安全** —— 无缓冲区溢出、释放后使用或双重释放
- **线程安全** —— 在编译时防止数据竞争
- **无未定义行为** —— 除非在显式标记的 `unsafe` 块中
- **零成本抽象** —— 安全性无需运行时开销

pvmfw 代码库使用 `#![no_std]` 以最小化可信计算基，`unsafe` 块仅限于：

- 硬件寄存器访问
- 汇编指令（HVC 调用、内存屏障）
- 用于 FDT 解析的裸指针操作
- 阶段间内存交接

### 56.16.4 DICE 链完整性

DICE 链在引导阶段之间提供密码学绑定。密钥派生遵循 Open DICE 规范：

```
CDI_Attest_pub, CDI_Attest_priv = KDF_ASYM(KDF(CDI_Attest))
```

来自 `packages/modules/Virtualization/docs/pvm_dice_chain.md` 的要求：

> - KDF：必须使用 RFC 5869 中指定的 HKDF-SHA-512。
> - KDF_ASYM：必须使用以下支持的算法之一：
>   * Ed25519
>   * 带 NIST P-256 的 ECDSA（RFC 6979）
>   * 带 NIST P-384 的 ECDSA（RFC 6979）

供应商引导加载程序与 pvmfw 之间密钥派生的任何不匹配都会破坏证书链，导致远程证明、Secretkeeper 和 Trusted HAL 认证失败。
## 56.17 性能考量

### 56.17.1 内存开销

每个 VM 需要：

- **Microdroid 基础** -- 至少约 256 MiB（可配置）
- **pvmfw** -- 约 256 KiB 堆空间 + 48 KiB 栈空间
- **crosvm 开销** -- 每个设备进程的内存
- **页表** -- 客户机的 Stage-2 页表

### 56.17.2 大页（Huge Pages）

AVF 支持透明大页（Transparent Huge Pages，THP）以提升内存性能：

```rust
/// Ask the kernel for transparent huge-pages (THP). This is only a hint
/// and the kernel will allocate THP-backed memory only if globally enabled
/// by the system and if any can be found.
#[arg(short, long)]
hugepages: bool,
```

### 56.17.3 CPU 拓扑（CPU Topology）

`--cpu-topology` 选项控制 vCPU 分配：

```rust
fn parse_cpu_topology(s: &str) -> Result<CpuTopology, String> {
    match s {
        "one_cpu" => Ok(CpuTopology::CpuCount(1)),
        "match_host" => Ok(CpuTopology::MatchHost(true)),
        _ if s.starts_with("cpu_count=") => {
            let val = s.strip_prefix("cpu_count=").unwrap();
            Ok(CpuTopology::CpuCount(val.parse().map_err(|e|
                format!("Invalid CPU Count: {e}"))?))
        }
        _ => Err(format!("Invalid cpu topology {s}")),
    }
}
```

`match_host` 在客户机中镜像主机的 CPU 拓扑，这对性能敏感的工作负载和正确的 NUMA 行为至关重要。

### 56.17.4 I/O 性能调优

Microdroid 在 init.rc 中应用了若干 I/O 优化：

```
# Disable proactive compaction
write /proc/sys/vm/compaction_proactiveness 0
# Disable dm-verity prefetch (reduces I/O)
write /sys/module/dm_verity/parameters/prefetch_cluster 0
# Maximize swappiness
write /proc/sys/vm/swappiness 100
# Increase watermark scale factor for memory reclaim
write /proc/sys/vm/watermark_scale_factor 600
```

### 56.17.5 内存与存储气球（Ballooning）：与 Android 共存

完整的 Debian 桌面（第 56.15 节）既消耗内存也消耗磁盘，而它运行的手机还必须保持 Android 的响应速度。让两者共享固定预算的技术是**气球（ballooning）**——需要明确的是，这是一个*标准的虚拟化概念*，并非新的 Android 子系统。virtio **气球**是客户机内部的驱动程序，宿主机可以*充气*（客户机分配页面并将其交还给宿主机，从而缩减客户机可用空间）或*放气*（宿主机将内存归还给客户机）。crosvm 在 `devices/src/virtio/balloon.rs` 中实现了该设备；**存储气球**是将相同思想应用于稀疏磁盘映像。这两者在 Android 中都不是新事物。

Android 贡献的是*策略*，它根据应用生命周期驱动气球，从而让 Linux VM 在未被使用的那一刻立即归还资源：

- **`MemBalloonController`**（`android/TerminalApp/.../MemBalloonController.kt`）是 Terminal 应用的生命周期观察者。在 `onResume` 时，它将气球放气至 0——“为虚拟机提供最大可用内存”——这样前台运行的 Linux 桌面就能使用全部 RAM。在 `onStop`（后台运行）时，它通过 `vm.setMemoryBalloonByPercent()` 逐步从 `INITIAL_PERCENT` 向 `MAX_PERCENT` 充气，步长为 `INFLATION_STEP_PERCENT`，从而将 RAM 归还给 Android。
- **`StorageBalloonWorker`** 对磁盘执行类似的任务，受 `terminal_storage_balloon` 标志控制（“启用存储气球以支持稀疏磁盘”）；VM 配置中也包含 `auto_memory_balloon`。
- **`IGuestAgent.trimAsync()`** — `IGuestAgent` 接口上的一个方法（第 56.30 节；该接口在 17 版本中移到了 `virtualizationcommon` 包，但 `trimAsync` 本身在更早之前就已存在）— 允许宿主机在 Android 内存压力下，在粗略气球的基础上额外请求客户机*修剪*其自身内存（丢弃缓存、回收内存）。

```mermaid
graph TD
    FG["Terminal app foreground<br/>(Linux desktop active)"] -->|"onResume"| DEFLATE["Deflate balloon to 0%<br/>(guest gets maximum RAM)"]
    BG["Terminal app backgrounded"] -->|"onStop"| INFLATE["Inflate balloon INITIAL% -> MAX%<br/>in steps (reclaim guest RAM)"]
    PRESSURE["Android memory pressure"] -->|"IGuestAgent.trimAsync()"| TRIM["Guest trims caches / reclaims"]
    DEFLATE --> GUEST["Maximum memory for the guest OS"]
    INFLATE --> HOST["Pages returned to Android"]
    TRIM --> HOST
    style DEFLATE fill:#4CAF50,color:#fff
    style INFLATE fill:#FF9800,color:#fff
    style HOST fill:#2196F3,color:#fff
```

结合大页（56.17.2）和上述 I/O 调优，气球技术使得重量级客户操作系统成为合作的好伙伴而非内存霸占者——这正是 pKVM 托管 OS 融合故事的性能侧面。
## 56.18 Vsock 通信

### 56.18.1 概述

AVF 使用 vsock（虚拟机套接字，Virtual Machine Sockets）实现宿主机与客户机 VM 之间的通信。Vsock 提供了类似于 TCP/UDP 的套接字接口，但运行在无需网络配置的虚拟传输层上。

### 56.18.2 CID 分配

每个 VM 会获得一个唯一的 CID（上下文 ID，Context ID）用于 vsock 寻址。VirtualizationService 负责管理 CID 分配：

```rust
const GUEST_CID_MIN: Cid = 2048;
const GUEST_CID_MAX: Cid = 65535;
const SYSPROP_LAST_CID: &str = "virtualizationservice.state.last_cid";
```

特殊 CID 值：

- `VMADDR_CID_HYPERVISOR` (0) — 虚拟机监控器（Hypervisor）
- `VMADDR_CID_LOCAL` (1) — 本地回环（Local loopback）
- `VMADDR_CID_HOST` (2) — 宿主机（Host）
- 2048-65535 — 由 VirtualizationService 管理的客户机 VM

### 56.18.3 通信通道

AVF 使用 vsock 建立多个内部通信通道：

```mermaid
graph LR
    subgraph "Guest VM"
        MM["microdroid_manager"]
        PAYLOAD["VM Payload"]
        ADBD["adbd"]
    end

    subgraph "Host"
        VS["VirtualizationService"]
        VIRTMGR["virtmgr"]
        ADB["adb"]
    end

    MM <-->|"vsock: lifecycle\ncallbacks"| VIRTMGR
    PAYLOAD <-->|"vsock: Binder RPC"| VS
    ADBD <-->|"vsock: 5555"| ADB
    MM <-->|"vsock: tombstones"| VS
```

### 56.18.4 基于 Vsock 的 Binder

VM 负载 API（VM Payload API）允许通过 vsock 托管 Binder RPC 服务器：

```c
// Host a Binder server in the VM, accessible from the host
void AVmPayload_runVsockRpcServer(
    AIBinder* service,
    unsigned int port,
    AVmPayload_VsockRpcServerCallback onReady,
    void* param);
```

这使得宿主机应用与 VM 负载之间能够在无需网络协议栈的情况下进行结构化的 RPC 通信。

---
## 56.19 加密存储

### 56.19.1 架构

Microdroid 为需要在重启间保留数据的虚拟机（VM）提供加密持久存储。该存储由主机侧的文件支持，但使用从 VM 的 DICE 链派生的密钥进行加密。

```mermaid
graph TB
    subgraph "Host"
        FILE["Encrypted store file\n(/data/...)"]
    end

    subgraph "crosvm"
        VIRTIO_BLK["virtio-blk\n(encrypted store disk)"]
    end

    subgraph "Microdroid"
        DM_CRYPT["dm-crypt"]
        MOUNT["/mnt/encryptedstore"]
        MM["microdroid_manager"]
    end

    FILE --> VIRTIO_BLK
    VIRTIO_BLK --> DM_CRYPT
    DM_CRYPT --> MOUNT
    MM -->|"derive key\nfrom DICE CDI_Seal"| DM_CRYPT
```

### 56.19.2 密钥派生

加密密钥从 VM 的 `CDI_Seal` 值（DICE 链的一部分）派生而来。这确保了：

1. 只有同一个 VM（相同的代码、相同的配置）才能解密数据
2. 不同的 VM 实例无法访问其他实例的数据
3. 回滚后的 VM 版本无法访问新版本的数据
4. 主机无法解密数据（它从未看到密钥）

### 56.19.3 存储生命周期

```mermaid
sequenceDiagram
    participant App as Host App
    participant VS as VirtualizationService
    participant CV as crosvm
    participant MM as microdroid_manager
    participant FS as Encrypted Store

    App->>VS: Create VM with encryptedStorageImage
    VS->>CV: Pass storage file as virtio-blk disk
    CV->>MM: VM boots, disk available

    MM->>MM: Derive encryption key from CDI_Seal
    MM->>FS: Setup dm-crypt on virtio-blk device
    MM->>FS: Mount at /mnt/encryptedstore

    MM->>MM: Set microdroid_manager.encrypted_store.status=mounted
    Note over MM,FS: init.rc restorecon and tuning

    MM->>MM: Set microdroid_manager.encrypted_store.status=ready
    Note over MM,FS: Payload can now use /mnt/encryptedstore
```

### 56.19.4 存储大小管理

存储可以预先分配或调整大小：

```rust
let storage = if let Some(ref path) = config.storage {
    if !path.exists() {
        command_create_partition(
            service,
            path,
            config.microdroid.storage_size.unwrap_or(10 * 1024 * 1024),
            PartitionType::ENCRYPTEDSTORE,
        )?;
    } else if let Some(storage_size) = config.microdroid.storage_size {
        set_encrypted_storage(service, path, storage_size)?;
    }
    Some(open_parcel_file(path, true)?)
} else {
    None
};
```

默认大小为 10 MiB，可通过 `--storage-size` 配置。

---
## 56.20 可更新虚拟机与密钥保管者（Secretkeeper）

### 56.20.1 更新问题

当虚拟机的代码更新时，DICE（Dynamic Identity Composition Engine）链会发生变化，因为代码测量值不同。这意味着 CDI（Composite Device Identifier）值会改变，任何用旧 CDI 加密的数据都无法被新版本解密。

### 56.20.2 密钥保管者（Secretkeeper）协议

密钥保管者（Secretkeeper）通过提供一种安全的键值存储来解决这个问题，该存储在虚拟机更新后仍然存在。虚拟机将其秘密存储在 Secretkeeper 中，而不是直接用 DICE 派生密钥加密。

```mermaid
sequenceDiagram
    participant VM_v1 as VM (version 1)
    participant SK as Secretkeeper HAL
    participant VM_v2 as VM (version 2)

    Note over VM_v1,SK: Initial provisioning
    VM_v1->>SK: Store secret (key=vm_id, value=data_key)
    SK->>SK: Verify VM identity via DICE chain
    SK->>SK: Store encrypted with platform key

    Note over VM_v2,SK: After update
    VM_v2->>SK: Retrieve secret (key=vm_id)
    SK->>SK: Verify VM identity (new DICE chain)
    SK->>SK: Check rollback protection
    SK-->>VM_v2: Return data_key
    VM_v2->>VM_v2: Decrypt persistent data with data_key
```

pvmfw（Protected VM Firmware）集成负责处理支持 Secretkeeper 的虚拟机：

```rust
if verified_boot_data.has_capability(Capability::SecretkeeperProtection) {
    perform_deferred_rollback_protection(verified_boot_data)?;
    Ok((false, instance_hash.unwrap(), true))
}
```

### 56.20.3 用于 Secretkeeper 的虚拟机参考设备树（VM Reference DT）

虚拟机参考设备树（pvmfw 配置版本 1.2）提供了一种机制，用于安全地将 Secretkeeper 公钥传递给虚拟机：

> 虚拟机参考设备树的用例包括：
>
> - 将 Secretkeeper 硬件抽象层（HAL）实现的公钥传递给每个虚拟机。
> - 传递厂商哈希树摘要（vendor hashtree digest），以运行经过验证的厂商映像（verified vendor image）的 Microdroid。

引导加载程序（bootloader）将 Secretkeeper 公钥添加到主机设备树（host device tree）的 `/avf/reference/` 下，pvmfw 会验证：如果在虚拟机的设备树中出现相同属性，其值必须与参考值匹配。

---
## 56.21 早期虚拟机（Boot-Time VMs）

### 56.21.1 概念

AVF 支持在设备启动期间、完整 Android 用户空间可用之前启动的早期虚拟机（early VMs）。相关文档位于 `packages/modules/Virtualization/docs/early_vm.md`。

早期虚拟机用于：

- 必须从首次启动就可用的安全关键服务
- 需要在 Android init 完成之前启动的 TEE（可信执行环境）服务
- 需要可信执行环境的硬件初始化

### 56.21.2 启动顺序集成

```mermaid
graph TB
    ABL["Android Bootloader"] --> KERNEL["Linux Kernel Boot"]
    KERNEL --> PKVM["pKVM Initialization"]
    PKVM --> EARLY_VM["Early VM Start"]
    EARLY_VM --> INIT["Android init"]
    INIT --> VS["VirtualizationService"]
    VS --> REGULAR_VM["Regular VM Start"]
```
## 56.22 深入调试

### 56.22.1 调试策略

调试策略（Debug Policy）控制受保护虚拟机（Protected VM）可用的调试功能。它作为 DTBO 在 pvmfw 配置数据（条目 1）中传递。

调试策略（Debug Policy）仅在 DICE 链指示调试模式时应用：

```rust
// The bootloader should never pass us a debug policy when the boot is secure
if debug_policy.is_some() && !dice_debug_mode {
    warn!("Ignoring debug policy, DICE handover does not indicate Debug mode");
    debug_policy = None;
}
```

### 56.22.2 调试级别

`vm` CLI 支持两个调试级别：

```rust
fn parse_debug_level(s: &str) -> Result<DebugLevel, String> {
    match s {
        "none" => Ok(DebugLevel::NONE),
        "full" => Ok(DebugLevel::FULL),
        _ => Err(format!("Invalid debug level {s}")),
    }
}
```

- **`none`** -- 生产模式（Production mode）。无控制台输出，无日志记录，无 ADB。
- **`full`** -- 调试模式（Debug mode）。有控制台输出、日志记录，并在 Microdroid 中可访问 ADB。

### 56.22.3 早期控制台

为调试早期启动问题，可启用早期控制台（earlycon）以在正常控制台驱动初始化前获取内核输出：

```rust
if config.debug.enable_earlycon() {
    if cfg!(target_arch = "aarch64") {
        custom_config.extraKernelCmdlineParams
            .push(String::from("earlycon=uart8250,mmio,0x3f8"));
    } else if cfg!(target_arch = "x86_64") {
        custom_config.extraKernelCmdlineParams
            .push(String::from("earlycon=uart8250,io,0x3f8"));
    }
    custom_config.extraKernelCmdlineParams
        .push(String::from("keep_bootcon"));
}
```

对于受保护虚拟机（Protected VM），pvmfw 控制 UART 访问。可调试的有效负载（Payload）在 pvmfw 移交后保持 UART 映射：

```rust
// Keep UART MMIO_GUARD-ed for debuggable payloads, to enable earlycon.
let keep_uart = cfg!(debuggable_vms_improvements) && debuggable_payload;
```

### 56.22.4 GDB 调试

crosvm 支持对客户机内核（Guest Kernel）进行 GDB 远程调试：

```rust
/// Port at which crosvm will start a gdb server to debug guest kernel.
/// Note: this is only supported on Android kernels android14-5.15 and higher.
#[arg(long)]
gdb: Option<NonZeroU16>,
```

用法：

```shell
# Start VM with GDB server
adb shell /apex/com.android.virt/bin/vm run-microdroid \
    --debug full --gdb 1234

# Forward the port
adb forward tcp:1234 tcp:1234

# Connect with GDB
gdb-multiarch vmlinux -ex "target remote :1234"
```

### 56.22.5 设备树转储

`--dump-device-tree` 选项捕获虚拟机的设备树（Device Tree）以进行检查：

```rust
#[arg(long)]
dump_device_tree: Option<PathBuf>,
```

这对于调试设备分配问题或验证 pvmfw 生成的已清理 FDT（Flattened Device Tree）非常有用。

### 56.22.6 虚拟机回调调试

`vm` CLI 实现了用于打印虚拟机生命周期事件的回调（Callback）：

```rust
struct Callback {}

impl vmclient::VmCallback for Callback {
    fn on_payload_started(&self, _cid: i32) {
        eprintln!("payload started");
    }

    fn on_payload_ready(&self, _cid: i32) {
        eprintln!("payload is ready");
    }

    fn on_payload_finished(&self, _cid: i32, exit_code: i32) {
        eprintln!("payload finished with exit code {exit_code}");
    }

    fn on_error(&self, _cid: i32, error_code: ErrorCode, message: &str) {
        eprintln!("VM encountered an error: code={error_code:?}, message={message}");
    }
}
```

---
## 56.23 测试基础设施

### 56.23.1 测试套件

AVF 包含多个测试套件：

| 测试套件 | 用途 |
|---|---|
| `MicrodroidHostTestCases` | 宿主机侧集成测试 |
| `MicrodroidTestApp` | VM 内部测试应用 |
| `MicrodroidTests` | DICE 链条验证、启动验证 |
| pvmfw 单元测试 | 固件级单元测试 |
| crosvm e2e 测试 | 端到端 VM 测试 |
| VTS 测试 | 针对 HAL 合规性的厂商测试套件 |

### 56.23.2 DICE 链条验证测试

`protectedVmHasValidDiceChain` 测试验证以下内容：

1. 所有 DICE 链条字段符合 Android DICE 配置文件
2. 该链条是一个有效的证书链条，其中每个证书的主体公钥验证下一个证书的签名

来自 `packages/modules/Virtualization/docs/pvm_dice_chain.md`：

> 该测试从受保护模式下的 Microdroid VM 内部获取 DICE 链条，并使用 hwtrust 库检查以下属性。

### 56.23.3 运行特定测试

```shell
# Run all Microdroid host tests
atest MicrodroidHostTestCases

# Run specific DICE chain test
atest MicrodroidTests#protectedVmHasValidDiceChain

# Run with verbose output
atest MicrodroidHostTestCases -v

# Run VTS tests for capabilities HAL
atest VtsHalVirtualizationCapabilitiesTargetTest
```

### 56.23.4 测试 VM 配置

测试使用 `EmptyPayloadApp` 作为基线 VM 负载：

```rust
fn find_empty_payload_apk_path() -> Result<PathBuf, Error> {
    const GLOB_PATTERN: &str =
        "/apex/com.android.virt/app/**/EmptyPayloadApp*.apk";
    let mut entries: Vec<PathBuf> = glob(GLOB_PATTERN)
        .context("failed to glob")?
        .filter_map(|e| e.ok())
        .collect();
    match entries.pop() {
        Some(path) => Ok(path),
        None => Err(anyhow!("No apks match {}", GLOB_PATTERN)),
    }
}
```

---
## 56.24 构建系统集成

### 56.24.1 APEX 构建

`com.android.virt` APEX 使用 `banchan` 构建目标进行构建：

```shell
banchan com.android.virt aosp_arm64
UNBUNDLED_BUILD_SDKS_FROM_SOURCE=true m apps_only dist
```

### 56.24.2 Microdroid 镜像构建

Microdroid 系统镜像作为 APEX 的一部分构建。构建配置文件位于 `packages/modules/Virtualization/build/microdroid/`：

- `microdroid.json` —— VM 配置模板
- `init.rc` —— Init 进程配置
- `fstab.microdroid` —— 文件系统挂载表
- `build.prop` —— 系统属性
- `cgroups.json` —— Cgroup 配置
- `bootconfig.*` —— 架构特定的引导配置
- `microdroid_manifest.xml` —— Android 清单
- `microdroid_group` / `microdroid_passwd` —— 用户/组定义

### 56.24.3 pvmfw 构建

pvmfw 使用 vmbase 基础设施构建为裸机二进制文件：

```
packages/modules/Virtualization/guest/pvmfw/
    Android.bp       # Build rules
    src/             # Rust source code
    platform_arm64.dts   # ARM64 device tree source
    platform_x86_64.dts  # x86_64 device tree source
    avb/             # AVB verification keys
    testdata/        # Test data
```

构建生成 `pvmfw.bin`，它包含在 APEX 中，并可选地写入设备上的专用 `pvmfw` 分区。

### 56.24.4 产品配置

要在产品中启用 AVF，请将以下内容添加到产品 Makefile：

```makefile
$(call inherit-product, packages/modules/Virtualization/build/apex/product_packages.mk)
```

对于支持受保护 VM 的设备，可能需要额外配置：

```makefile
PRODUCT_BUILD_PVMFW_IMAGE := true
PRODUCT_AVF_REMOTE_ATTESTATION_DISABLED := false
```

---
## 56.25 特性标志与条件编译

### 56.25.1 pvmfw 中的 Cargo 特性标志

pvmfw 使用 Rust 的 `cfg` 属性来根据目标平台有条件地编译特性：

```rust
// instance.img-based rollback protection
} else if cfg!(feature = "instance-img") {
    perform_legacy_rollback_protection(fdt, dice_inputs, cdi_seal, instance_hash)
}

// Legacy raw DICE handover compatibility (Android T)
Err(config::Error::InvalidMagic) if cfg!(feature = "compat-raw-dice-handover") => {
    warn!("Assuming the appended data to be a raw DICE handover");
    Some(Self::LegacyDiceHandover(&mut data[..DICE_CHAIN_SIZE]))
}

// Debuggable VM improvements
let keep_uart = cfg!(debuggable_vms_improvements) && debuggable_payload;

// DICE chain changes
let bytes_for_next = if cfg!(dice_changes) {
    Cow::Borrowed(bytes)
} else {
    Cow::Owned(truncated_bytes)
};
```

### 56.25.2 vm CLI 中的构建时特性标志

`vm` 命令行工具使用 `cfg` 块来控制可能并非在所有平台上都可用的特性：

```rust
// Network support
#[cfg(network)]
#[arg(short, long)]
network_supported: bool,

// Vendor modules
#[cfg(vendor_modules)]
#[arg(long)]
vendor: Option<PathBuf>,

// Device assignment
#[cfg(device_assignment)]
#[arg(long)]
devices: Vec<PathBuf>,

// TEE services allowlist
#[cfg(tee_services_allowlist)]
#[arg(long)]
tee_services: Vec<String>,

// Debuggable VM improvements
#[cfg(debuggable_vms_improvements)]
#[arg(long)]
enable_earlycon: bool,

// VM-to-host services
#[cfg(vm_to_host_services)]
#[arg(long)]
host_services: Vec<String>,
```

每个特性标志都附带一个运行时访问器，当该特性未被编译时，会返回默认值：

```rust
impl CommonConfig {
    fn network_supported(&self) -> bool {
        cfg_if::cfg_if! {
            if #[cfg(network)] {
                self.network_supported
            } else {
                false
            }
        }
    }
}
```

### 56.25.3 VirtualizationService 特性标志

VirtualizationService 对 LLPVM（长期运行的保护虚拟机）维护服务使用了 `cfg`：

```rust
if cfg!(llpvm_changes) {
    let maintenance_service =
        BnVirtualizationMaintenance::new_binder(
            service.clone(), BinderFeatures::default()
        );
    register(MAINTENANCE_SERVICE_NAME, maintenance_service)?;
}
```

### 56.25.4 crosvm 特性标志

crosvm 广泛使用 Cargo 特性来控制可选组件：

```rust
#[cfg(feature = "composite-disk")]
use disk::create_composite_disk;

#[cfg(feature = "qcow")]
use disk::QcowFile;

#[cfg(feature = "gpu")]
use devices::virtio::vhost::user::device::run_gpu_device;

#[cfg(feature = "net")]
use devices::virtio::vhost::user::device::run_net_device;

#[cfg(feature = "audio")]
use devices::virtio::vhost::user::device::run_snd_device;

#[cfg(feature = "balloon")]
use vm_control::BalloonControlCommand;

#[cfg(feature = "pci-hotplug")]
use vm_control::client::do_net_add;

#[cfg(feature = "scudo")]
#[global_allocator]
static ALLOCATOR: scudo::GlobalScudoAllocator = scudo::GlobalScudoAllocator;
```

对于 Android 构建，会启用 `scudo` 分配器以强化内存分配，而 GPU/音频特性通常被禁用，因为 Microdroid VM 是无外设的。
## 56.26 与其他虚拟化解决方案的比较

### 56.26.1 AVF 与传统 Hypervisor（虚拟机监控器）对比

| 方面 | AVF/pKVM | 类型 1 虚拟机监控器（例如 Xen） | 类型 2（例如 QEMU/KVM） |
|---|---|---|---|
| TCB 规模 | 最小（pKVM 运行于 EL2） | 大（完整虚拟机监控器） | 非常大（宿主机操作系统 + QEMU） |
| 宿主机信任度 | 不可信（针对 pVM） | 部分可信 | 完全可信 |
| 内存隔离 | 第二阶段强制隔离 | 第二阶段强制隔离 | 第二阶段强制隔离 |
| DICE 远程证明 | 内置支持 | 非标准 | 非标准 |
| 设备模型 | crosvm（Rust 语言，沙箱化） | 多种 | QEMU（C 语言，单体架构） |
| 客户操作系统 | Microdroid（最小化 Android） | 任意 | 任意 |
| 主要用例 | 移动端机密计算 | 服务器虚拟化 | 桌面/服务器虚拟机 |

### 56.26.2 AVF 与 ARM CCA（机密计算架构）对比

ARM 机密计算架构（ARM Confidential Compute Architecture，CCA）将 Realm（领域）作为机密计算的硬件特性引入。pKVM 旨在与 CCA 兼容（在支持的环境中）：

```mermaid
graph TB
    subgraph "Current (pKVM)"
        EL2_PKVM["EL2: pKVM Hypervisor"]
        NS_HOST["Non-Secure: Host"]
        NS_GUEST["Non-Secure: Protected VM"]
    end

    subgraph "Future (ARM CCA)"
        EL2_RMM["EL2: Realm Management Monitor"]
        NS_HOST2["Non-Secure: Host"]
        REALM["Realm: Protected VM"]
    end
```

pvmfw 的 README 文档中承认了这种向前兼容性：

> pVM 概念并非 Google 独有。满足隔离/内存访问限制的合作伙伴定义的虚拟机（SoC/OEM）同样属于 pVM。
## 56.27 AVF 多租户（Multitenancy）

在 Android 16 中，一个 Microdroid VM 托管一个由单个应用拥有的单个负载（payload）。Android 17（即 26Q2 版本）增加了多租户功能，允许多个互不信任的负载共享一个虚拟机，同时彼此保持隔离。当一个机密工作负载想要组合来自多个所有者的代码（例如，一个 APK 负载加上一个平台 APEX），而不必为每个负载分别运行在其自己的 VM 中而承担每次 VM 启动、内存和证明（attestation）成本时，这一点就至关重要。

### 56.27.1 签名的租户配置（The Signed TenancyConfig）

信任模型是「由 VM 所有者对可信共居的签名声明」。VM 所有者编写一条 `TenancyConfig`，其中列出了允许进入 VM 的每个租户（tenant），任何未在该配置中描述的负载都将被 pVM 实例拒绝。来自 `packages/modules/Virtualization/docs/multitenancy.md`：

> 我们引入 TenancyConfig，它是由 VM 所有者对可信共居作出的签名声明。这本质上是对每个允许进入 VM 的租户的描述；任何未在此配置中描述的其他负载都应由 pVM 实例丢弃。此配置将由用例所有者签名，并反映在 pVM 证书（DICE 链）中。

具体来说，`TenancyConfig` 是嵌入在 APK 中的负载配置 JSON 文件，通常通过 `VirtualMachineConfig#setPayloadConfigPath` 设置。由于该配置是已签名负载的一部分，它会被度量到 DICE 链（第 56.1.6 节）中，因此被准入的租户集合成为 VM 可验证身份的一部分，而不是不可信主机可以篡改的内容。

### 56.27.2 租户配置模式（Tenant Configuration Schema）

配置模式位于 `packages/modules/Virtualization/libs/libmicrodroid_payload_metadata/config/src/lib.rs`。顶层结构体 `VmPayloadConfig` 增加了一个 `tenants: Vec<TenantConfig>` 字段（第 45 行）。每个 `TenantConfig` 是一个枚举，由 `package` 字段标记为 APK 租户或 APEX 租户（第 151-158 行）：

```rust
#[serde(tag = "package")]
pub enum TenantConfig {
    #[serde(rename = "apex")]
    Apex(TenantConfiguration),
    #[serde(rename = "apk")]
    Apk(TenantConfiguration),
}
```

两种变体都携带一个 `TenantConfiguration`（第 203-222 行）：

```rust
pub struct TenantConfiguration {
    pub name: String,                         // tenant package name
    pub uid: u32,                             // unique, in [10000, 65534]
    pub task: Option<Task>,                   // optional entry point
    pub min_version: u64,                     // minimum rollback_index/version_code
    pub expected_authority: ExpectedAuthority,// signing authority
    pub cgroup_config: Option<CgroupConfig>,  // optional memory cgroup limits
}
```

`expected_authority` 是一个按构建类型（build type）划分的映射（第 162-172 行），这样同一个配置可以跨越 `dev-keys`、`test-keys` 和 `release-keys` 构建工作：

```rust
pub struct ExpectedAuthority {
    #[serde(rename = "dev-keys")]     pub dev_key: String,
    #[serde(rename = "test-keys")]    pub test_key: String,
    #[serde(rename = "release-keys")] pub release_key: String,
}
```

在运行时，`ExpectedAuthority::resolve_authority()`（第 182-198 行）会读取 `ro.build.tags` 系统属性，并选择匹配的权威（authority）字符串，当该标签不存在时则回退到 `release-keys` 的值。权威值是签名证书（对于 APK 租户）或签名公钥（对于 APEX 租户）的十六进制编码 SHA-512 哈希。

下图展示了签名配置如何塑造一个多租户 VM。

```mermaid
graph TB
    OWNER["VM owner authors<br/>TenancyConfig (JSON)"]
    OWNER -->|"signed, set via<br/>setPayloadConfigPath"| APK["Owner APK payload"]
    APK -->|"measured into DICE"| DICE["pVM DICE chain"]
    APK --> MM["microdroid_manager<br/>(in-guest)"]
    T1["Tenant APK<br/>com.android.microdroid.test"] --> MM
    T2["Tenant APEX<br/>com.android.virt"] --> MM
    MM -->|"validate against<br/>TenancyConfig"| CHECK{"All tenants<br/>match config?"}
    CHECK -->|"yes"| RUN["Tenants run<br/>(isolated by uid/SELinux)"]
    CHECK -->|"no"| REJECT["Payload rejected"]
```

### 56.27.3 microdroid_manager 中的租户验证（Tenant Validation）

验证在客户机（guest）内部的 `microdroid_manager` 中运行，代码位于 `packages/modules/Virtualization/guest/microdroid_manager/src/tenant_config.rs`。`validate_tenants_against_tenant_config()` 函数（第 32-119 行）强制了四个不变条件（invariants），在文件顶部有文档记录：

1. 提供的租户 APK 和 APEX 必须与配置中描述的集合完全匹配，通过包名进行比较（第 42-68 行）。计数不匹配则会失败并返回 `PayloadInvalidConfig`。
2. 配置中的租户排序无关紧要；通过第 37-40 行构建的 `HashMap` 按名称查找。
3. 租户的 `rollback_index`（如果没有回滚索引，则使用 `version_code`）必须至少为 `min_version`（第 101-107 行），以防止回滚到存在漏洞的构建版本。
4. 签名权威必须与 `expected_authority` 匹配。对于 APK，权威值为 `hex::encode(&apk_data.cert_hash)`（第 96 行）；对于 APEX，则为 `hex::encode(Sha512::hash(&apex_data.public_key))`（第 84 行）。空的期望权威被视为「任意」并跳过检查（第 110 行）。

由于 `expected_authority` 现在在模式中是必填的（一个反序列化测试强制执行此要求），因此没有锁定其签名者就无法准入租户。第 217-218 行的注释解释了原因：Microdroid 不会将权威数据持久化存储在防回放的实例规格（instance spec）中，因此权威必须随着每次启动时的签名配置一起传递。

Android 17 中此多租户 pVM 模型的一个具体使用者是 **AiSeal**，即平台用于设备端 AI 主机负载的密封环境。其 VM 内的原生主机服务位于 `frameworks/native/services/aisealhostservice/`，它会加载一个 `VmPayloadConfig` 以及一个包含多个租户的 `AiSealPayloadConfig`，这些租户的 `exported_services` 通过 vsock 从主机访问（`aisealhostservice/src/config.rs`、`aisealhostservice/src/main.rs`）。该 VM 默认受保护，但受 `service.aiseal.protected_vm` 属性（`config.rs` 中的 `AISEAL_PROTECTED_VM_FLAG`，默认为 `true`）的门控，该属性可以选择一个非保护 VM（当保护 VM 不可用时，例如在 Cuttlefish 上，见第 56.1.5 节）。AiSeal 框架和 API 表面，以及其按用户处理密钥的方式，将在第 51 章中介绍。
## 56.28 Trusty 作为保护虚拟机

Android 17 允许参考可信执行环境操作系统 Trusty 以 pVM 形式运行，而不仅限于 TrustZone 安全世界。「Trusty pVM」是一个由 AVF 管理的保护虚拟机（Protected VM, pVM），运行 Trusty 内核及其内置可信应用，并通过 pKVM 与主机隔离，与 Microdroid 完全相同。其设计文档位于 `packages/modules/Virtualization/guest/trusty/docs/trusty_vm.md`。

### 56.28.1 为何在 pVM 中运行 TEE

将 TEE 工作负载迁移到 pVM 中，可为其提供 pKVM 强制的内存边界和基于 DICE 的身份标识，同时无需消耗稀缺的安全世界资源。为适应 AVF 环境，Trusty 内核扩展了多项能力（trusty_vm.md，第 10-35 行）：

- **基于 PCI 的 Virtio-vsock**，用于主机与 VM 之间的通信。
- **基于 FF-A 的 virtio-msg 之上的 Virtio-vsock**，这是一个通道，允许 Trusty pVM 通过 Arm 固件框架（Firmware Framework for Arm, FF-A）与 TrustZone 安全分区通信。FF-A 内存共享使主机内核不介入通信缓冲区，从而抵抗主机信息泄露攻击。
- **设备树解析**，包括携带 DICE 链的 pvmfw 内存区域，为 pVM 提供可验证的身份。
- **PSCI** 用于 CPU 开关管理，以及 **ARM TRNG** 用于熵源。

### 56.28.2 构建与签名 Trusty 载荷

Trusty pVM 镜像是一个已签名的单一 ELF 文件：Trusty 内核及其所有 TA 均内置其中，因为 Trusty pVM 目前尚不支持动态加载 TA（trusty_vm.md，第 228-231 行）。该镜像由一系列 Soong 规则生成（trusty_vm.md，第 37-121 行）：

1. 一个 `genrule`（例如 `trusty_security_vm_arm64.bin`）将 Trusty 编译为原始二进制文件。
2. 一个 `avb_add_hash_footer` 规则（`trusty_security_vm_signed_bin`）对其进行签名并添加 pvmfw 尾部。关键参数：`private_key`（AOSP 中使用 `:avb_testkey_rsa4096`，生产环境需重新签名）、`partition_name: "boot"`（作为 AVB 域分隔符）、用于可重现构建的固定公开 `salt`、由 `platform_security_patch_timestamp` 设置的 `rollback_index`，以及携带 `com.android.virt.cap` 和 `com.android.virt.name` 的 `props`。
3. 一个 `cc_genrule`/`cc_object`/`cc_binary` 链将已签名的 blob 包装成 crosvm 可加载的 ELF 文件，并通过 `prebuilt_etc` 安装为 `trusty_security_vm.elf`。

`com.android.virt.name` 属性是签名中唯一由 AVF 管理的值。如 trusty_vm.md 所述（第 96-101 行），这可以防止恶意主机利用同一密钥签名的两个 Trusty VM 在基于 DICE 的身份验证中互相冒充。

### 56.28.3 启动器及其 CLI

pVM 由 `trusty_security_vm_launcher` 二进制文件启动，该文件位于 `packages/modules/Virtualization/guest/trusty/security_vm/launcher`，是一个 Rust 服务，通常在设备启动时通过 `.rc` 文件调用。其参数解析位于 `.../launcher/src/main.rs`，构建的 `VmConfig` 以及 `run_vm()` 入口点在 `.../launcher/src/lib.rs`（`vm_launcher` crate，结构体在第 35 行，`run_vm` 在第 74 行）。

CLI 标志（main.rs，第 35-83 行）包括 `--kernel`（已签名的 ELF）、`--protected`、`--name`、`--memory-size-mib`、`--rpc-services-config`（可重复）、`--cpu-topology`（`one-cpu` 或 `match-host`）、`--vm-instance-id` 和 `--allow-ffa`。FF-A 标志特殊：设置后，启动器将其转换为单个 TEE 服务请求，即定义在 main.rs 第 33 行的 `guest_ffa_tee_service` 常量（第 138-141 行）：

```rust
let tee_services = match args.allow_ffa {
    true => vec![GUEST_FFA_TEE_SERVICE.to_owned()],
    false => Vec::new(),
};
```

下图展示了 Trusty pVM 启动和服务暴露流程。

```mermaid
sequenceDiagram
    participant Init as "init (.rc service)"
    participant Launcher as "trusty_security_vm_launcher"
    participant VS as "VirtualizationService"
    participant Trusty as "Trusty pVM"
    participant Client as "Host client"

    Init->>Launcher: "start with --kernel, --protected, --allow-ffa"
    Launcher->>VS: "run_vm(VmConfig)"
    VS->>Trusty: "boot signed ELF as pVM"
    Launcher->>VS: "createAccessorBinder(rpc service, vsock port)"
    Launcher->>Launcher: "register IAccessor in servicemanager"
    Client->>Launcher: "look up IAccessor/<iface>/<instance>"
    Client->>Trusty: "BinderRPC over vsock"
```

由于 `--allow-ffa` 需要 `CAP_IPC_OWNER` 权限，启用 FF-A 的启动器当前在其 `.rc` 文件中以 `user root` 运行；非 FF-A 的 Trusty pVM 以 `user system` 运行（trusty_vm.md，第 166-177 行）。此 root 要求是已知的临时措施，有待后续优化。

### 56.28.4 实例身份、RPC 服务与早期启动

Trusty pVM 使用一个静态定义的 64 字节实例 ID，由 `gen_instance_id_for_vm_with_trusted_hal.py` 根据 JSON 配置文件（例如 `.../launcher/security_vm_instance_id_config.json`）生成（trusty_vm.md，第 181-220 行）。对于安全 VM，该配置将其标记为持久化（`"is_vm_persistent": true`），固定到 `"system"` 分区，并分配一个固定的 `vm_primary_uuid`。主机始终提供实例 ID，但这只是 DICE 链的一个输入，本身并非安全保证。

启动器作为 pVM 通过 BinderRPC 实现的 AIDL 服务的访问器。每个服务在 `--rpc-services-config` JSON 条目中描述，包含 `port`、`accessor_name` 和 `internal_rpc_service_name`（main.rs 中的 `RpcServiceConfig`，第 178-183 行），并在 `.rc` 文件中声明对应的 `IAccessor` 实例，以便主机进程发现它们。`register_accessor_service()`（main.rs，第 192-206 行）调用 `createAccessorBinder` 并将结果注册到服务管理器中。

必须在 `/data` 挂载前运行的安全 VM 使用早期启动：它们从早期 VM 范围获取固定 CID，并通过安装在 `/system_ext/etc/avf/` 下的 `early_vms.xml` 映射到其启动器，由 `early_virtmgr` 提供服务（trusty_vm.md，第 291-310 行；另请参阅第 56.6.11 节）。
## 56.29 受保护虚拟机（pVM）的 TEE 服务访问

上述 Trusty FF-A 通道是 Android 17 一个更通用机制的一个实例：受保护虚拟机（pVM）预先声明它们可能访问的可信执行环境（TEE）服务。宿主机不能静默授予 pVM 安全世界访问权限；访问受 SELinux 控制，并且对于 vendor 服务，还受硬件抽象层（HAL）控制。

### 56.29.1 在配置上声明 TEE 服务

TEE 服务通过 VM raw config 请求。AIDL 字段是 `String[] teeServices`，位于 `packages/modules/Virtualization/android/virtualizationservice/aidl/android/system/virtualizationservice/VirtualMachineRawConfig.aidl`（第 141 行），镜像于 `VirtualMachineAppConfig.aidl`（第 149 行）。Native 客户端通过 Android 17 引入的 libavf LLNDK 中的 `AVirtualMachineRawConfig_addTeeService` 来填充该字段，该函数声明在 `packages/modules/Virtualization/libs/libavf/include/android/virtualization.h`（第 238-239 行，`__INTRODUCED_IN(37)`）并在 `.../libs/libavf/src/lib.rs`（第 326-339 行）中实现，它验证 UTF-8 字符串并将其推送到 `config.teeServices`。头文件记录了约束条件：

> TEE 服务仅支持受保护虚拟机。尝试为具有 TEE 服务的非受保护虚拟机创建 `AVirtualMachine_createRaw` 将失败。
> ... 供应商定义的 TEE 服务必须以 `vendor.` 为前缀。

服务名称必须与某个 `tee_service_contexts` SELinux 文件（例如 `/system/etc/selinux/plat_tee_service_contexts` 或 vendor 等效文件）中的标签匹配，这使得 TEE 服务名称成为策略控制的能力，而非自由格式的字符串。

### 56.29.2 SELinux 门控与 Vendor HAL 移交

当虚拟机被创建时，`virtmgr` 实施策略。在 `packages/modules/Virtualization/android/virtmgr/src/virtualmachine.rs`（第 704-726 行）中，它首先拒绝非受保护虚拟机上的 TEE 服务，然后调用 `check_tee_service_permission(&caller_secontext, &config.teeServices)`。该函数位于 `.../virtmgr/src/selinux.rs`（第 231-242 行），通过 `TeeServiceSelinuxBackend`（封装了 `selinux_android_tee_service_context_handle`，第 125-142 行）将每个服务名称解析为其 SELinux 上下文，并使用 `tee_service` 类和 `use` 权限检查调用者：

```rust
for tee_service in tee_services {
    let tee_service_ctx = backend.lookup(tee_service)?;
    check_access(caller_ctx, &tee_service_ctx, "tee_service", "use")
        .with_context(|| format!("permission denied for {tee_service:?}"))?;
}
```

然后，内置服务和以 `vendor.` 为前缀的服务分叉。唯一的内置服务是 `guest_ffa_tee_service`，crosvm 将其转换为 `--ffa=auto` 参数（`.../virtmgr/src/crosvm.rs`，第 1176-1189 行）—— 这是第 56.28 节中的 Trusty FF-A 路径。Vendor 服务需要 `IVmCapabilitiesService` HAL（第 56.7.1 节）：`virtmgr` 将它们分离出来（virtualmachine.rs，第 714-719 行），如果 HAL 不存在则拒绝启动（第 721-726 行）。当存在 vendor 服务时，虚拟机以挂起状态启动（`start_suspended: !vendor_tee_services.is_empty()`，第 817 行）；然后 `virtmgr` 在 HAL 上调用 `grantAccessToVendorTeeServices(vm_pfd, vendor_tee_services)`（`handle_vendor_tee_services_internal`，第 1504-1516 行），之后才通过 `resume_full()`（第 1519 行）恢复虚拟机。这是第 56.7.4 节中已经展示的能力授予序列的具体实现。
## 56.30 客户机内的 Linux 虚拟机管理

第 56.15 节中的图形加速 Linux 虚拟机需要在客户机内运行一个小型代理，以便宿主机能够管理客户机的生命周期。Android 17 新增了 `linux_vm_manager`，这是一个宿主机工具集的 Rust 二进制文件，在 Debian 客户机*内部*运行，并通过 vsock 向宿主机暴露管理接口。其源代码位于 `packages/modules/Virtualization/guest/linux_vm_manager/`。

### 56.30.1 通过 vsock 回连宿主机

启动时（`.../linux_vm_manager/src/main.rs`），管理器通过 RPC-binder vsock 连接拨号宿主机端的 `IVirtualMachineService`。它使用 `vsock::get_local_cid()` 读取自身的 CID，并连接到 `VMADDR_CID_HOST`（`get_vms_rpc_binder`，第 31-40 行）：

```rust
let port = vsock::get_local_cid().context("Could not determine local CID")?;
let session = RpcSession::new();
session.set_max_incoming_threads(1);
session.setup_vsock_client(VMADDR_CID_HOST, port)
```

随后，它启动一个 `DebianService` RPC 服务，并通过 `service.registerGuestAgent(&guest_agent)`（main.rs，第 53-61 行）向宿主机注册一个客户机内的 `GuestAgent`。管理器故意不作为静态可执行文件——其 `Android.bp` 中警告说 `static_executable: true` 会导致 binder 运行时因 `SIGSEGV` 崩溃——并且它引入了 AVF 中其他位置已使用的辅助 crate（`forwarder_guest_launcher`、`shutdown_runner`、`storage_balloon_agent`），以便客户机能够转发端口、调整存储气球并正常关机。

### 56.30.2 IGuestAgent 接口

该代理实现了 `IGuestAgent`，定义在 `packages/modules/Virtualization/android/virtualizationservice/aidl/android/system/virtualizationcommon/IGuestAgent.aidl` 中。Linux 虚拟机管理器的实现在 `.../linux_vm_manager/src/guest_agent.rs`（第 32-39 行）中，当前连接了优雅关机路径：

```rust
impl IGuestAgent for GuestAgent {
    fn shutdownAsync(&self) -> BinderResult<()> {
        shutdown_runner::power_off().map_err(|e| { /* ... */ })
    }
}
```

`registerGuestAgent` 是 `IVirtualMachineService` 的方法 1（`.../aidl/android/system/virtualmachineservice/IVirtualMachineService.aidl`，第 37 行）；宿主机通过 `IVirtualMachine.getGuestAgent()` 暴露已注册的代理，并通过 `IVirtualMachineCallback.onGuestAgentRegistered(cid, guestAgent)` 通知回调。然后宿主机通过调用 `IGuestAgent` 的方法（如 `shutdownAsync()`、`trimAsync()` 以及用户生命周期钩子 `userUnlocked`、`userLocked`、`userRemoved`）驱动客户机，这些调用通过相同的 vsock binder 通道进行。注意，`linux_vm_manager` 是针对 `_non_microdroid` 的 AIDL 变体（`android.system.virtualmachineservice_non_microdroid`、`android.system.virtualizationcommon_non_microdroid`）构建的，这反映了它在完整的 Linux 客户机（而非 Microdroid）中运行。

下图展示了客户机内代理与宿主机之间的通信。

```mermaid
graph LR
    subgraph "Host (Android)"
        VMS["IVirtualMachineService"]
        VM["IVirtualMachine.getGuestAgent()"]
    end
    subgraph "Linux guest (Debian)"
        LVM["linux_vm_manager"]
        GA["GuestAgent<br/>(IGuestAgent impl)"]
        DS["DebianService<br/>RPC server"]
    end
    LVM -->|"vsock to VMADDR_CID_HOST"| VMS
    LVM -->|"registerGuestAgent(GA)"| VMS
    VMS --> VM
    VM -->|"shutdownAsync()/trimAsync()"| GA
    LVM --> GA
    LVM --> DS
```
## 56.31 动手尝试

### 56.31.1 检查设备支持

首先，验证你的设备是否支持虚拟化：

```shell
# Check for KVM support
adb shell ls -la /dev/kvm

# Check VM support via the vm tool
adb shell /apex/com.android.virt/bin/vm info
```

在支持的设备上预期输出：

```
Both protected and non-protected VMs are supported.
Hypervisor version: 1.0
/dev/kvm exists.
/dev/vfio/vfio does not exist.
VFIO-platform is not supported.
Assignable devices: []
Available OS list: ["microdroid"]
Debug policy: none
```

### 56.31.2 运行一个 Microdroid 虚拟机

最简单的方式是使用 shell 辅助脚本来运行 VM：

```shell
# Run a non-protected Microdroid VM
packages/modules/Virtualization/android/vm/vm_shell.sh start-microdroid

# Run a protected Microdroid VM with auto-connect
packages/modules/Virtualization/android/vm/vm_shell.sh \
    start-microdroid --auto-connect -- --protected
```

或者直接使用 `vm` 工具：

```shell
# Run Microdroid directly
adb shell /apex/com.android.virt/bin/vm run-microdroid

# Run protected with debug output
adb shell /apex/com.android.virt/bin/vm run-microdroid \
    --protected \
    --debug full \
    --console /data/local/tmp/virt/console.txt \
    --log /data/local/tmp/virt/log.txt
```

### 56.31.3 构建负载应用

创建一个最小的 VM 负载：

**原生负载（C++）：**

```cpp
// my_payload.cpp
#include <stdio.h>

extern "C" int AVmPayload_main() {
    printf("Hello from Microdroid VM!\n");
    // Payload code runs here
    return 0;
}
```

**构建规则（Android.bp）：**

```blueprint
cc_library_shared {
    name: "MyMicrodroidPayload",
    srcs: ["my_payload.cpp"],
    shared_libs: ["libvm_payload#current"],
    sdk_version: "current",
}

android_app {
    name: "MyPayloadApp",
    srcs: ["**/*.java"],
    jni_libs: ["MyMicrodroidPayload"],
    use_embedded_native_libs: true,
    sdk_version: "current",
}
```

**运行负载：**

```shell
# Build and install
TARGET_BUILD_APPS=MyPayloadApp m apps_only dist
adb install out/dist/MyPayloadApp.apk

# Get the installed APK path
APK_PATH=$(adb shell pm path com.example.mypayloadapp | cut -d: -f2)

# Run the VM
TEST_ROOT=/data/local/tmp/virt
adb shell /apex/com.android.virt/bin/vm run-app \
    --log $TEST_ROOT/log.txt \
    --console $TEST_ROOT/console.txt \
    $APK_PATH \
    $TEST_ROOT/MyPayloadApp.apk.idsig \
    $TEST_ROOT/instance.img \
    --instance-id-file $TEST_ROOT/instance_id \
    --payload-binary-name MyMicrodroidPayload.so
```

### 56.31.4 Java API 使用

从 Android 应用进行编程式 VM 管理：

```java
// Create VM configuration
VirtualMachineConfig config = new VirtualMachineConfig.Builder(context)
    .setPayloadBinaryName("MyMicrodroidPayload.so")
    .setDebugLevel(VirtualMachineConfig.DEBUG_LEVEL_FULL)
    .setProtectedVm(true)
    .setMemoryBytes(256 * 1024 * 1024)  // 256 MiB
    .build();

// Create and start the VM
VirtualMachineManager vmm = context.getSystemService(VirtualMachineManager.class);
VirtualMachine vm = vmm.getOrCreate("my-vm", config);
vm.setCallback(executor, new VirtualMachineCallback() {
    @Override
    public void onPayloadStarted(VirtualMachine vm) {
        Log.i(TAG, "Payload started");
    }

    @Override
    public void onPayloadReady(VirtualMachine vm) {
        Log.i(TAG, "Payload ready");
    }

    @Override
    public void onPayloadFinished(VirtualMachine vm, int exitCode) {
        Log.i(TAG, "Payload finished: " + exitCode);
    }

    @Override
    public void onError(VirtualMachine vm, int errorCode, String message) {
        Log.e(TAG, "VM error: " + message);
    }
});
vm.run();
```

### 56.31.5 运行测试

AVF 包含全面的测试套件：

```shell
# Run the main Microdroid host tests
atest MicrodroidHostTestCases

# Run the Microdroid app tests
atest MicrodroidTestApp

# Verify DICE chain validity (pVM required)
atest MicrodroidTests#protectedVmHasValidDiceChain
```

### 56.31.6 调试 VM

**控制台输出：**

```shell
# Direct console to a file
adb shell /apex/com.android.virt/bin/vm run-microdroid \
    --console /data/local/tmp/console.txt

# Read console output
adb shell cat /data/local/tmp/console.txt
```

**GDB 调试：**

```shell
# Start VM with GDB server
adb shell /apex/com.android.virt/bin/vm run-microdroid \
    --debug full --gdb 1234

# Connect GDB (from host)
adb forward tcp:1234 tcp:1234
gdb-multiarch -ex "target remote :1234"
```

**早期控制台（earlycon）：**

```shell
# Enable earlycon for early boot debugging
adb shell /apex/com.android.virt/bin/vm run-microdroid \
    --debug full --enable-earlycon
```

**列出运行中的 VM：**

```shell
adb shell /apex/com.android.virt/bin/vm list
```

**设备树转储：**

```shell
# Dump the VM's device tree for inspection
adb shell /apex/com.android.virt/bin/vm run-microdroid \
    --dump-device-tree /data/local/tmp/vm_dt.dtb
```

### 56.31.7 自定义 VM 配置

对于高级用例，你可以创建自定义 VM 配置：

```json
{
    "name": "my-custom-vm",
    "kernel": "/data/local/tmp/Image",
    "initrd": "/data/local/tmp/initramfs.img",
    "params": "console=hvc0 earlycon=uart8250,mmio,0x3f8",
    "disks": [
        {
            "partitions": [
                {
                    "label": "rootfs",
                    "path": "/data/local/tmp/rootfs.img"
                }
            ],
            "writable": false
        }
    ],
    "protected": false,
    "memory_mib": 512,
    "platform_version": "~1.0"
}
```

使用以下命令运行：

```shell
adb push my_vm_config.json /data/local/tmp/
adb shell /apex/com.android.virt/bin/vm run /data/local/tmp/my_vm_config.json
```

### 56.31.8 检查 AVF 组件

**APEX 内容：**

```shell
# List what's inside the AVF APEX
adb shell ls -la /apex/com.android.virt/

# Check the pvmfw binary
adb shell ls -la /apex/com.android.virt/etc/pvmfw.bin

# Check the Microdroid images
adb shell ls -la /apex/com.android.virt/etc/fs/
```

**系统属性：**

```shell
# Check hypervisor status
adb shell getprop ro.boot.hypervisor.vm.supported
adb shell getprop ro.boot.hypervisor.protected_vm.supported
adb shell getprop ro.boot.hypervisor.version

# Check AVF features
adb shell /apex/com.android.virt/bin/vm check-feature-enabled remote_attestation
adb shell /apex/com.android.virt/bin/vm check-feature-enabled vendor_modules
adb shell /apex/com.android.virt/bin/vm check-feature-enabled device_assignment
```

### 56.31.9 从源码构建 AVF

要从 AOSP 源码构建完整的 AVF 栈：

```shell
# Set up build environment
source build/envsetup.sh
lunch aosp_cf_x86_64_phone-userdebug  # or aosp_panther-userdebug for Pixel 7

# Build the entire system (including AVF)
m

# Or build just the AVF APEX for faster iteration
banchan com.android.virt aosp_arm64  # or aosp_x86_64
UNBUNDLED_BUILD_SDKS_FROM_SOURCE=true m apps_only dist

# Install the APEX
adb install out/dist/com.android.virt.apex
adb reboot
```

### 56.31.10 故障排除

**VM 启动失败：**

- 检查 `/dev/kvm` 是否存在：`adb shell ls -la /dev/kvm`
- 验证 APEX 是否已安装：`adb shell pm list packages | grep virt`
- 检查 logcat：`adb logcat -s VirtualizationService:* virtmgr:* crosvm:*`

**受保护 VM 失败：**

- 验证 pKVM 是否启用：`adb shell getprop ro.boot.hypervisor.protected_vm.supported`
- 检查 pvmfw 路径：`adb shell getprop hypervisor.pvmfw.path`
- 检查控制台输出中的 pvmfw 重启原因

**性能问题：**

- 使用 `--hugepages` 支持透明大页
- 使用 `--cpu-topology match_host` 匹配主机 CPU 拓扑
- 使用 `--boost-uclamp` 保证基准测试稳定性

### 56.31.11 远程证明演示

`packages/modules/Virtualization/android/VmAttestationDemoApp/` 下的 `VmAttestationDemoApp` 演示了 pVM 负载如何请求远程证明：

```cpp
// Inside VM payload
extern "C" int AVmPayload_main() {
    // Generate a challenge (typically from a remote server)
    uint8_t challenge[32];
    // ... fill challenge from server ...

    // Request attestation
    AVmAttestationResult* result = nullptr;
    int status = AVmPayload_requestAttestation(challenge, sizeof(challenge), &result);
    if (status != 0) {
        // Attestation failed
        return status;
    }

    // Use the attestation result
    // - Get the certificate chain
    // - Get the attested private key
    // - Send certificate to remote server for verification

    AVmPayload_freeAttestationResult(result);
    return 0;
}
```

设备内部的证明流程：

```mermaid
sequenceDiagram
    participant Payload as pVM Payload
    participant MM as microdroid_manager
    participant VS as VirtualizationService
    participant SVM as Service VM (RKP)
    participant RKP as RKP Server

    Payload->>MM: AVmPayload_requestAttestation(challenge)
    MM->>VS: Forward attestation request
    VS->>SVM: Start Service VM (if not running)
    VS->>SVM: Send CSR + pVM DICE chain
    SVM->>SVM: Validate pVM DICE chain
    SVM->>RKP: Submit RKP VM DICE chain + CSR
    RKP->>RKP: Verify RKP VM identity
    RKP-->>SVM: Signed certificate chain
    SVM-->>VS: Attestation result
    VS-->>MM: Certificate chain + key
    MM-->>Payload: AVmAttestationResult
```

---
## 概述

Android 虚拟化框架（Android Virtualization Framework）代表了 Android 安全架构中的根本性转变，将硬件支持的机密计算（hardware-backed confidential computing）引入移动设备。各个关键组件协同工作，构建了一个完整的虚拟化生态系统：

- **受保护的内核虚拟机（pKVM）** 在异常等级2（EL2）提供基础的内存隔离保障
- **受保护虚拟机固件（pvmfw）** 在每个受保护虚拟机（protected VM）中建立信任根（root of trust）
- **crosvm** 以按设备进行沙箱（per-device sandboxing）的方式管理虚拟机
- **Microdroid** 为虚拟机负载（VM payloads）提供极简的 Android 运行时
- **虚拟化服务（VirtualizationService）** 从用户空间编排整个生命周期
- **DICE 认证（DICE attestation）** 提供从只读存储器（ROM）到负载的加密信任链

该框架采用纵深防御（defense in depth）设计：即使宿主机内核被攻破，受保护虚拟机的机密依然安全。crosvm 与 pvmfw 均采用 Rust 实现，在最关键的安全组件中提供了内存安全保证。

### 关键源码路径

| 组件 | 路径 |
|---|---|
| AVF 模块 | `packages/modules/Virtualization/` |
| VirtualizationService | `packages/modules/Virtualization/android/virtualizationservice/` |
| virtmgr | `packages/modules/Virtualization/android/virtmgr/` |
| vm CLI | `packages/modules/Virtualization/android/vm/` |
| composd | `packages/modules/Virtualization/android/composd/` |
| pvmfw | `packages/modules/Virtualization/guest/pvmfw/` |
| 服务虚拟机（Service VM） | `packages/modules/Virtualization/guest/service_vm/` |
| Microdroid 构建 | `packages/modules/Virtualization/build/microdroid/` |
| 虚拟机负载 API（VM Payload API） | `packages/modules/Virtualization/libs/libvm_payload/` |
| Java API | `packages/modules/Virtualization/libs/framework-virtualization/` |
| crosvm | `external/crosvm/` |
| 虚拟机能力硬件抽象层（VM Capabilities HAL） | `hardware/interfaces/virtualization/capabilities_service/` |
| DICE 链文档 | `packages/modules/Virtualization/docs/pvm_dice_chain.md` |
| 远程认证文档 | `packages/modules/Virtualization/docs/vm_remote_attestation.md` |
| 关闭文档 | `packages/modules/Virtualization/docs/shutdown.md` |
| 设备分配文档 | `packages/modules/Virtualization/docs/device_assignment.md` |