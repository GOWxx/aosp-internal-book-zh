# 第 40 章：安全性

Android 的安全架构是消费者设备规模下部署的最全面、多层防御体系之一。从引导加载程序到内核、系统服务以及应用框架，每个组件都参与了一种多层次的「深度防御（defense-in-depth）」策略。本章将逐一讲解每个主要子系统——SELinux 强制访问控制、验证启动、硬件支持的密钥存储、Trusty TEE、生物识别认证、应用沙箱、加密以及网络安全——并在每一步阅读实际的 AOSP 源代码。

---
## 40.1  Android 安全模型（Security Model）

### 40.1.1  设计原则

Android 的安全模型基于以下四个基本原则：

1. **应用沙盒（Application sandboxing）**——每个应用使用自己的 Linux UID 运行，拥有独立的进程和私有数据目录。
2. **最小权限（Least privilege）**——应用启动时几乎没有权限，必须显式请求这些权限。用户或系统策略会分别授予（或拒绝）每一项权限。
3. **纵深防御（Defense in depth）**——不信任任何单一机制。内核沙盒、SELinux MAC、seccomp-BPF 以及用户空间权限检查各自作为独立的防护层。
4. **默认安全（Secure by default）**——新功能在发布时处于锁定状态，必须显式地放宽限制。

### 40.1.2  分层防御概述

```mermaid
graph TB
    subgraph "Hardware Root of Trust"
        HW[Boot ROM / Fuses]
        TEE[TEE: Trusty / TrustZone]
        StrongBox[StrongBox SE]
    end

    subgraph "Bootloader"
        AVB[Android Verified Boot]
        RollbackProt[Rollback Protection]
    end

    subgraph "Kernel Layer"
        SELinux[SELinux MAC]
        Seccomp[seccomp-BPF]
        Namespaces[Linux Namespaces]
        DmVerity[dm-verity]
        FBE[File-Based Encryption]
    end

    subgraph "Framework Layer"
        Permissions[Runtime Permissions]
        Sandbox[App Sandbox / UID isolation]
        Keystore[Keystore2 Service]
        Gatekeeper[Gatekeeper]
        Biometrics[Biometrics Framework]
        NetSec[Network Security Config]
    end

    subgraph "Application Layer"
        AppSig[APK Signing v2/v3/v4]
        AppPerms[Declared Permissions]
        AppSandbox[Per-app sandbox]
    end

    HW --> AVB
    TEE --> Keystore
    TEE --> Gatekeeper
    StrongBox --> Keystore
    AVB --> DmVerity
    SELinux --> Sandbox
    Seccomp --> Sandbox
    Namespaces --> Sandbox
    FBE --> Keystore
    Permissions --> AppPerms
    Sandbox --> AppSandbox
```

### 40.1.3  应用签名

每个 APK 在安装前必须签名。Android 支持多种签名方案：

| 方案 | 引入版本 | 工作原理 |
|------|----------|----------|
| v1 (JAR) | Android 1.0 | 通过 `META-INF/` 对单个 ZIP 条目进行签名 |
| v2 | Android 7.0 | 将整个 APK 作为二进制块进行签名 |
| v3 | Android 9 | 在 v2 基础上增加密钥轮换支持 |
| v3.1 | Android 13 | 添加轮换最小 SDK 版本（rotation-min-sdk-version） |
| v4 | Android 11 | 生成独立的 `.idsig` 文件用于增量安装 |

签名确立了开发者的身份。包管理器将其用于：

- **升级验证（Upgrade verification）**——更新必须使用与已安装包相同的密钥进行签名。
- **共享 UID（Shared UID）**——使用相同密钥签名的两个包可以请求相同的 Linux UID 并共享数据。
- **签名权限（Signature permissions）**——某些权限仅授予使用平台密钥签名的包。

### 40.1.4  权限模型

Android 为权限定义了三个保护级别：

- **普通（normal）**——安装时自动授予（例如 `INTERNET`）。
- **危险（dangerous）**——运行时需要用户明确同意（例如 `CAMERA`、`READ_CONTACTS`）。
- **签名（signature）**——仅授予使用与声明该权限的应用（或平台）相同证书签名的应用。

权限的强制检查发生在多个层面：

1. **框架层检查**——Java/Kotlin 代码中的 `Context.checkPermission()`。
2. **Binder 服务检查**——服务检查调用方的 UID 和 PID。
3. **内核层检查**——即使框架层检查被绕过，SELinux 和 Linux DAC 也能阻止未授权访问。

### 40.1.5  从硬件到应用的信任链

```mermaid
flowchart LR
    A["Hardware Root of Trust<br/>Fuses + Boot ROM"] --> B["Bootloader<br/>Verified Boot"]
    B --> C["Kernel + dm-verity<br/>Verified Partitions"]
    C --> D["init + SELinux<br/>MAC Policy Loaded"]
    D --> E["Zygote<br/>Forks App Processes"]
    E --> F["App Sandbox<br/>UID + SELinux + seccomp"]
```

信任链始于不可修改的硬件（SoC 启动 ROM 中熔断的公钥），并扩展至每一层，最终到达应用。如果该链条中的任何一环被破坏，设备都能检测到并作出响应（根据策略拒绝启动、显示警告或擦除数据）。

### 40.1.6  安全边界定义

理解 Android 安全需要明确定义信任边界：

| 边界 | 内部（受信任） | 外部（不受信任） |
|------|----------------|------------------|
| 硬件信任根（Hardware root of trust） | 熔断密钥、启动 ROM | 所有软件 |
| TEE 边界 | Trusty 内核 + TA | Linux 内核、Android 框架 |
| 内核边界 | 内核代码、已加载模块 | 所有用户空间进程 |
| 系统服务边界 | system_server、特权守护进程 | 应用、不可信代码 |
| 应用沙盒边界 | 应用自身的进程和数据 | 其他应用、系统内部 |

每个边界由不同的机制强制实现：

- 硬件信任根：物理熔丝、一次性可编程存储器。
- TEE 边界：ARM TrustZone 硬件（TZASC、EL3 安全监控器）。
- 内核边界：CPU 特权环（EL0 vs EL1）、页表隔离。
- 系统服务边界：SELinux 类型强制 + Linux DAC。
- 应用沙盒：UID 隔离 + SELinux + seccomp-BPF + 挂载命名空间。

### 40.1.7  威胁模型

Android 的安全模型考虑了以下威胁主体：

1. **恶意应用（Malicious apps）**——试图窃取其他应用数据、提升权限或在卸载后仍持久存在的应用。
2. **网络攻击者（Network attackers）**——能够观察并篡改网络流量（例如在公共 WiFi 上）的对手。
3. **物理攻击者（Physical attackers）**——拥有设备物理访问权限的对手（被盗手机、法医检查）。
4. **供应链攻击者（Supply chain attackers）**——试图将恶意代码注入操作系统镜像或引导加载程序的行为。
5. **内部威胁（Insider threats）**——运行在提升权限下的被攻破的供应商代码或 HAL。

每个安全子系统针对特定的威胁主体：

```mermaid
graph LR
    subgraph "Threats"
        MA[Malicious Apps]
        NA[Network Attackers]
        PA[Physical Attackers]
        SC[Supply Chain]
    end

    subgraph "Defenses"
        Sandbox[App Sandbox]
        TLS[TLS + Cert Pinning]
        FBE_d[FBE + Verified Boot]
        AVB_d[AVB + dm-verity]
    end

    MA --> Sandbox
    NA --> TLS
    PA --> FBE_d
    SC --> AVB_d
```

### 40.1.8  多用户安全

Android 支持在单台设备上使用多个用户。每个用户拥有：

- 唯一的 `userId`（0、10、11……）。
- 独立的加密存储（每个用户的 CE 和 DE 密钥）。
- 独立的已安装应用，具有按用户区分的 UID（appId + userId * 100000）。
- 独立的锁屏凭证。
- SELinux 中的 MLS（多级安全）类别，以防止跨用户数据访问，即使在同一应用内也是如此。

SELinux MLS 类别根据用户 ID 分配，在 MAC 层为不同用户创建加密隔离。

### 40.1.9  工作资料安全

Android 的工作资料（托管资料）为企业场景扩展了多用户安全：

- 工作应用使用独立的用户 ID（例如用户 10）运行。
- 独立的加密密钥保护工作数据。
- IT 管理员可以远程擦除工作资料，而不影响个人数据。
- 跨资料数据共享由设备策略控制器控制。
- 工作资料应用与个人应用并列显示，但位于沙盒中。

---
## 40.2  SELinux

SELinux（Security-Enhanced Linux，安全增强型 Linux）在 Android 上提供强制访问控制（MAC）。与传统的自主访问控制（DAC）不同（DAC 中文件所有者控制权限），SELinux 强制执行集中式策略，即使 root 进程也无法绕过。

### 40.2.1  Android 上的 SELinux 架构

自 Android 5.0 起，Android 已随附处于强制模式的 SELinux。策略在构建时从以下路径下的源文件编译：

```
system/sepolicy/
```

目录结构（15 个子目录）包括：

| 目录 | 用途 |
|-----------|---------|
| `public/` | 对供应商策略可见的类型和属性定义 |
| `private/` | 平台私有策略（allow、neverallow 规则） |
| `vendor/` | 供应商 HAL 策略 |
| `contexts/` | 文件、属性、服务上下文 |
| `mac_permissions/` | 用于应用签名的 MAC 权限 XML |
| `build/` | 构建系统集成 |
| `compat/` | 平台版本之间的兼容性映射 |
| `tools/` | 策略分析工具 |
| `tests/` | CTS 兼容的策略测试 |
| `apex/` | APEX 专用策略 |
| `prebuilts/` | 用于 API 级别兼容性的预构建策略 |
| `reqd_mask/` | 必需策略掩码 |
| `flagging/` | 特性标志控制策略 |
| `microdroid/` | pVM microdroid 策略 |
| `treble_sepolicy_tests_for_release/` | Treble 兼容性测试 |

### 40.2.2  类型强制（Type Enforcement，TE）

SELinux 类型强制是核心机制。每个进程都被分配一个「域（domain）」（类型），每个对象（文件、套接字、Binder 等）都被分配一个「类型」。仅当存在显式的 `allow` 规则时才允许访问。

基本规则语法为：

```
allow source_domain target_type:object_class permissions;
```

例如，以下是来自 `system/sepolicy/public/app.te` 的所有 zygote 生成应用的基础策略：

```te
###
### Domain for all zygote spawned apps
###
### This file is the base policy for all zygote spawned apps.
### Other policy files, such as isolated_app.te, untrusted_app.te, etc
### extend from this policy. Only policies which should apply to ALL
### zygote spawned apps should be added here.
###
type appdomain_tmpfs, file_type;
```

请注意设计注释：`public/` 只包含类型和属性定义，从不包含 `allow` 或 `neverallow` 语句。这些语句放在 `private/` 中。

### 40.2.3  域和属性

属性是类型的集合。它们允许编写一次性适用于多个域的规则。来自 `system/sepolicy/public/attributes`（490 行）：

```te
# All types used for devices.
attribute dev_type;

# All types used for processes.
attribute domain;

# All types used for filesystems.
attribute fs_type;

# All types used for files that can exist on a labeled fs.
attribute file_type;

# All types used for domain entry points.
attribute exec_type;

# All types used for /data files.
attribute data_file_type;

# All types used for app private data files in seapp_contexts.
attribute app_data_file_type;
```

`domain` 属性至关重要——它应用于每个进程类型。`private/domain.te` 中的规则适用于系统上的每个进程：

```te
# Rules for all domains.

# Allow reaping by init.
allow domain init:process sigchld;

# Intra-domain accesses.
allow domain self:process {
    fork
    sigchld
    sigkill
    sigstop
    signull
    signal
    getsched
    setsched
    getsession
    getpgid
    getcap
    setcap
    getattr
    setrlimit
};
allow domain self:fd use;
allow domain proc:dir r_dir_perms;
```

### 40.2.4  类型转换

当进程执行一个新的二进制文件时，SELinux 可以自动将其转换到新域。这就是 `init` 如何将守护进程生成到正确域中的方式：

```te
# When init runs /system/bin/vold, transition to vold domain
domain_auto_trans(init, vold_exec, vold)
```

`domain_auto_trans` 宏展开为：

```te
type_transition init vold_exec:process vold;
allow init vold:process transition;
allow vold vold_exec:file { read getattr map execute entrypoint };
```

### 40.2.5  通过 seapp_contexts 进行应用域分配

文件 `system/sepolicy/private/seapp_contexts`（216 行）根据应用的属性将应用映射到 SELinux 域：

```
# Input selectors:
#       isSystemServer (boolean)
#       isEphemeralApp (boolean)
#       user (string)
#       seinfo (string)
#       name (string)
#       isPrivApp (boolean)
#       minTargetSdkVersion (unsigned integer)
#       fromRunAs (boolean)
```

示例映射：

| 选择器 | 域 |
|----------|--------|
| `isSystemServer=true` | `system_server` |
| `user=system seinfo=platform` | `system_app` |
| `user=_app minTargetSdkVersion=37` | `untrusted_app` |
| `user=_app minTargetSdkVersion=34` | `untrusted_app_34` |
| `user=_app minTargetSdkVersion=32` | `untrusted_app_32` |
| `user=_app minTargetSdkVersion=30` | `untrusted_app_30` |
| `user=_app minTargetSdkVersion=29` | `untrusted_app_29` |
| `user=_isolated` | `isolated_app` |

版本化域（`untrusted_app_25`、`untrusted_app_27` 等）允许对旧应用逐步施加更严格的限制，同时保持向后兼容性。更新的 targetSdkVersion 应用获得最严格的规则。

### 40.2.6  Neverallow 规则

Neverallow 规则是编译时断言。它们不会生成运行时策略，而是防止任何人（包括供应商策略作者）编写违反所述不变量的规则。如果策略更改会违反 neverallow，构建将失败。

来自 `system/sepolicy/private/app_neverallows.te`（338 行），以下是代表性的 neverallow 规则：

```te
define(`all_untrusted_apps',`{
  ephemeral_app
  isolated_app
  isolated_app_all
  isolated_compute_app
  mediaprovider
  mediaprovider_app
  untrusted_app
  untrusted_app_25
  untrusted_app_27
  untrusted_app_29
  untrusted_app_30
  untrusted_app_all
}')

# Receive or send uevent messages.
neverallow all_untrusted_apps domain:netlink_kobject_uevent_socket *;

# Do not allow untrusted apps to register services.
neverallow all_untrusted_apps service_manager_type:service_manager add;

# Do not allow untrusted apps to use VendorBinder
neverallow all_untrusted_apps vndbinder_device:chr_file *;

# Do not allow untrusted apps to connect to the property service
neverallow { all_untrusted_apps -mediaprovider } property_socket:sock_file write;
neverallow { all_untrusted_apps -mediaprovider } init:unix_stream_socket connectto;
neverallow { all_untrusted_apps -mediaprovider } property_type:property_service set;

# Block calling execve() on files in an apps home directory.
# This is a W^X violation.  For compatibility, allow for targetApi <= 28.
neverallow {
  all_untrusted_apps
  -untrusted_app_25
  -untrusted_app_27
  -runas_app
} { app_data_file privapp_data_file }:file execute_no_trans;
```

针对不受信任应用的关键 neverallow 规则类别：

1. **禁止服务注册**——应用不能向 servicemanager 添加服务。
2. **禁止 VendorBinder 访问**——应用不能直接与供应商 HAL 通信。
3. **禁止属性修改**——应用不能设置系统属性。
4. **禁止内核接口访问**——不能使用 uevent 套接字，不能写入 sysfs，不能读取 debugfs，不能访问 /proc 敏感文件。
5. **禁止违反 W^X**——targetSdk >= 29 的应用不能在其主目录中执行文件。
6. **禁止硬链接**——防止绕过 installd 删除。
7. **限制套接字类型**——只允许 TCP/UDP/VSOCK，不允许原始/网络链路套接字。

### 40.2.7  HAL Neverallows

HAL 服务器也面临限制。来自 `system/sepolicy/private/hal_neverallows.te`：

```te
# only HALs responsible for network hardware should have privileged
# network capabilities
neverallow {
  halserverdomain
  -hal_bluetooth_server
  -hal_wifi_server
  -hal_wifi_hostapd_server
  -hal_wifi_supplicant_server
  -hal_telephony_server
  -hal_uwb_server
  ...
} self:global_capability_class_set { net_admin net_raw };
```

这确保受损的音频或摄像头 HAL 无法获得网络能力。

### 40.2.8  供应商 Sepolicy 拆分（Treble）

Project Treble 引入了平台和供应商 sepolicy 之间的拆分。该拆分支持独立的平台和供应商更新：

```mermaid
graph LR
    subgraph "Platform (Google)"
        Public["public/<br/>Exported types & attrs"]
        Private["private/<br/>Platform-only rules"]
    end

    subgraph "Vendor (OEM)"
        Vendor["vendor/<br/>HAL-specific rules"]
    end

    Public --> Vendor
    Private -.->|NOT visible| Vendor

    subgraph "Compatibility"
        Compat["compat/<br/>Version mappings"]
    end

    Compat --> Vendor
```

拆分的规则：

1. **public/** 中的类型和属性是 API 表面——供应商策略可以引用它们。
2. **private/** 中的类型和规则对供应商策略不可见。供应商策略不能使用针对私有类型的 `allow` 规则。
3. **compat/** 包含映射文件，用于跨平台版本将旧类型名称转换为新类型名称。
4. **vendor/** 包含供应商 HAL 实现特定的策略。

供应商 sepolicy 目录包含如下文件：

```
vendor/
  file.te
  file_contexts
  hal_atrace_default.te
  hal_audio_default.te
  hal_bluetooth_default.te
  hal_camera_default.te
  hal_fingerprint_default.te
  hal_gatekeeper_default.te
  hal_keymint_default.te
  ...
```

### 40.2.9  全局域规则

`private/domain.te` 文件包含适用于系统上每个进程的规则。它是最重要的策略文件之一（数百行）。来自 `system/sepolicy/private/domain.te` 的代表性规则：

```te
# Root fs.
allow domain tmpfs:dir { getattr search };
allow domain rootfs:dir search;
allow domain rootfs:lnk_file { read getattr };

# Device accesses.
allow domain device:dir search;
allow domain dev_type:lnk_file r_file_perms;
allow domain null_device:chr_file rw_file_perms;
allow domain zero_device:chr_file rw_file_perms;

# /dev/binder can be accessed by ... everyone! :)
allow { domain -hwservicemanager -vndservicemanager }
    binder_device:chr_file rw_file_perms;

# Restrict binder ioctls to an allowlist.
allowxperm domain binder_device:chr_file
    ioctl { unpriv_binder_ioctls };

# /dev/binderfs needs to be accessed by everyone too!
allow domain binderfs:dir { getattr search };
allow domain binderfs_features:dir search;
allow domain binderfs_features:file r_file_perms;

# Global access to cacerts, seccomp_policy, system libs
allow domain system_seccomp_policy_file:file r_file_perms;
allow domain system_security_cacerts_file:file r_file_perms;
allow domain system_linker_exec:file { execute read open getattr map };
allow domain system_lib_file:file { execute read open getattr map };
```

请注意即使是全局规则也经过精心范围限制。Binder 访问是通用的（它是 IPC 主干），但允许的 ioctl 被限制为非特权集合。`hwservicemanager` 和 `vndservicemanager` 被明确排除在访问标准 binder 设备之外，因为它们使用自己的设备（`hwbinder_device`、`vndbinder_device`）。

### 40.2.10  应用域策略（private/app.te）

文件 `system/sepolicy/private/app.te`（844 行）定义了所有 zygote 生成的应用进程的规则。关键访问类别：

**Keystore 访问：**
```te
allow { appdomain -isolated_app_all -ephemeral_app -sdk_sandbox_all }
    keystore:keystore2_key { delete use get_info grant rebind update };

use_keystore({ appdomain -isolated_app_all -ephemeral_app -sdk_sandbox_all })
```

**应用沙箱文件访问：**
```te
# App sandbox file accesses.
allow { appdomain -isolated_app_all -mlstrustedsubject -sdk_sandbox_all } {
  app_data_file
  privapp_data_file
}:dir create_dir_perms;
allow { appdomain -isolated_app_all -mlstrustedsubject -sdk_sandbox_all } {
  app_data_file
  privapp_data_file
}:file create_file_perms;
```

**Binder IPC：**
```te
# Use the Binder.
binder_use(appdomain)
# Perform binder IPC to binder services.
binder_call(appdomain, binderservicedomain)
# Perform binder IPC to other apps.
binder_call(appdomain, appdomain)
# Perform binder IPC to ephemeral apps.
binder_call(appdomain, ephemeral_app)
```

**app.te 中的 Neverallow 规则**（约 300 条 neverallow 规则的摘录）：

```te
# Superuser capabilities.
neverallow { appdomain -bluetooth -network_stack -nfc }
    self:capability_class_set *;

# Block device access.
neverallow appdomain dev_type:blk_file { read write };

# ptrace access to non-app domains.
neverallow appdomain { domain -appdomain }:process ptrace;

# The Android security model guarantees the confidentiality and
# integrity of application data and execution state. Ptrace bypasses
# those confidentiality guarantees.
neverallow {
  domain
  -appdomain
  -crash_dump
} appdomain:process ptrace;

# Write to rootfs.
neverallow appdomain rootfs:dir_file_class_set
    { create write setattr relabelfrom relabelto append unlink link rename };

# Write to /system.
neverallow appdomain system_file_type:dir_file_class_set
    { create write setattr relabelfrom relabelto append unlink link rename };

# Write to system-owned parts of /data.
neverallow appdomain system_data_file:dir_file_class_set
    { create write setattr relabelfrom relabelto append unlink link rename };

# Transition to a non-app domain (prevent domain escalation).
neverallow { appdomain -shell }
    { domain -appdomain -crash_dump -rs -virtualizationmanager }:process
    { transition };

# Sensitive app domains are not allowed to execute from /data
# to prevent persistence attacks.
neverallow {
  bluetooth
  isolated_app_all
  nfc
  radio
  shared_relro
  sdk_sandbox_all
  system_app
} {
  data_file_type
  -apex_art_data_file
  -dalvikcache_data_file
  -system_data_file
  -apk_data_file
}:file no_x_file_perms;

# Don't allow apps access to character devices.
neverallow appdomain {
    audio_device
    camera_device
    dm_device
    radio_device
    rpmsg_device
}:chr_file { read write };

# Apps cannot access proc/net tcp/udp tables.
neverallow { appdomain -shell } proc_net_tcp_udp:file *;
```

这些 neverallow 规则共同确保即使框架漏洞允许某代码路径被执行，内核级的 MAC 策略也会阻止该操作。

### 40.2.11  策略编译与加载

SELinux 策略在构建时编译，并由 `init` 在早期启动过程中加载。构建过程：

1. **m4 预处理**——扩展诸如 `domain_auto_trans`、`app_domain`、`net_domain` 等宏。
2. **策略编译**——`checkpolicy` 将 `.te` 文件编译为二进制策略。
3. **上下文编译**——`sefcontext_compile` 将 `file_contexts` 编译为二进制格式。
4. **CIL 编译**——自 Android 8.0 起，策略被编译为 CIL（公共中间语言）以支持平台/供应商拆分。
5. **策略验证**——`sepolicy_tests` 和 neverallow 检查作为构建时断言运行。
6. **加载**——`init` 通过 `/sys/fs/selinux/load` 从 `/system/etc/selinux/` 加载已编译的策略。

拆分策略加载流程：

```mermaid
sequenceDiagram
    participant Build as Build System
    participant Init as init (PID 1)
    participant Kernel as Linux Kernel

    Build->>Build: Compile platform policy (CIL)
    Build->>Build: Compile vendor policy (CIL)
    Build->>Build: Merge + check neverallows
    Build->>Build: Generate binary policy

    Init->>Init: Mount /system, /vendor
    Init->>Kernel: Load precompiled policy (/vendor/etc/selinux/precompiled_sepolicy)
    Kernel->>Kernel: Parse and install policy
    Kernel->>Init: Policy active, all processes labeled
    Init->>Init: Set SELinux to enforcing mode
```

### 40.2.12  使用 audit2allow

当 SELinux 阻止操作时，它会生成审计日志（一条「拒绝」记录）。`audit2allow` 工具将这些拒绝记录转换为候选的 allow 规则：

```bash
# Capture denials from the device
adb shell dmesg | grep 'avc:  denied' > denials.txt

# Generate allow rules
audit2allow -i denials.txt

# Generate a loadable policy module
audit2allow -i denials.txt -M my_module
```

示例拒绝记录及生成的规则：

```
# Denial:
avc:  denied  { read } for  pid=1234 comm="my_daemon"
  name="config.xml" dev="sda1" ino=5678
  scontext=u:r:my_daemon:s0 tcontext=u:object_r:system_file:s0
  tclass=file permissive=0

# audit2allow output:
allow my_daemon system_file:file read;
```

然而，盲目应用 `audit2allow` 的输出是危险的。正确的方法通常是为目标文件创建更具体的类型，而不是授予对 `system_file` 的广泛访问权限。

### 40.2.13  SELinux 上下文文件

多个上下文文件将文件系统路径、属性和服务映射到 SELinux 标签：

| 文件 | 用途 |
|------|---------|
| `file_contexts` | 将文件系统路径映射到文件类型 |
| `property_contexts` | 将系统属性映射到类型 |
| `service_contexts` | 将 binder 服务映射到类型 |
| `hwservice_contexts` | 将 HIDL 硬件服务映射到类型 |
| `seapp_contexts` | 将应用映射到域和数据类型 |
| `mac_permissions.xml` | 将应用签名映射到 seinfo 标签 |

### 40.2.14  常见调试技术

在开发新的系统服务或 HAL 时，SELinux 拒绝很常见。以下是系统的方法：

**步骤 1：识别拒绝**
```
avc:  denied  { write } for  pid=2456 comm="my_service"
  path="/data/misc/my_service/config"
  scontext=u:r:my_service:s0
  tcontext=u:object_r:system_data_file:s0
  tclass=file permissive=0
```

**步骤 2：分析拒绝组件**

- `source`：`my_service`（尝试访问的进程）
- `target`：`system_data_file`（被访问的对象）
- `class`：`file`（对象类型）
- `permission`：`write`（尝试的操作）

**步骤 3：确定正确的修复方案**

错误方法（过于宽泛）：
```te
# BAD: Grants access to all system_data_file
allow my_service system_data_file:file write;
```

正确方法（创建特定类型）：
```te
# In file.te:
type my_service_data_file, file_type, data_file_type;

# In file_contexts:
/data/misc/my_service(/.*)? u:object_r:my_service_data_file:s0

# In my_service.te:
allow my_service my_service_data_file:file create_file_perms;
allow my_service my_service_data_file:dir create_dir_perms;
```

**步骤 4：使用 neverallow 检查验证**

编写策略后，重新构建并检查是否违反任何 neverallow 规则。

### 40.2.15  SELinux MLS/MCS 用于用户隔离

Android 使用 MLS（多级安全）类别来隔离用户和应用。每个应用进程根据其用户 ID 和应用 ID 接收类别：

```
u:r:untrusted_app:s0:c42,c256,c512,c768
```

`c42,c256,c512,c768` 是从 UID 派生的 MLS 类别。两个进程仅在其类别兼容时才能访问彼此的文件。这提供了内核级别的隔离，用于：

- 不同的 Android 用户（用户 0 与用户 10）。
- 同一用户中的不同应用。
- 工作资料应用与个人应用。

类别分配由 `seapp_contexts` 控制：

```
# levelFrom=all determines the level from both UID and user ID.
# levelFrom=user determines the level from the user ID.
# levelFrom=app determines the level from the process UID.
```

---
## 40.3  验证启动 (AVB)

Android 验证启动（Android Verified Boot，AVB）确保所有执行的代码来自受信任的来源，而非攻击者或损坏所致。其实现位于：

```
external/avb/
```

### 40.3.1  AVB 架构

验证启动过程建立了一条从硬件熔丝到每个分区的信任链：

```mermaid
flowchart TD
    A["Hardware Root of Trust<br/>Boot ROM + Fused Public Key"] --> B[Bootloader Stage 1]
    B --> C["Bootloader Stage 2<br/>Reads vbmeta partition"]
    C --> D{"Verify vbmeta signature<br/>against fused key"}
    D -->|Valid| E[Parse vbmeta descriptors]
    D -->|Invalid| F["Show RED warning<br/>Refuse to boot or<br/>Allow with ORANGE warning"]
    E --> G["Hash Descriptors<br/>Verify boot, dtbo images"]
    E --> H["Hashtree Descriptors<br/>Set up dm-verity for<br/>system, vendor, product"]
    E --> I["Chain Partition Descriptors<br/>Follow vbmeta chain to<br/>other partitions"]
    G --> J[Load & boot kernel]
    H --> J
    I --> E
```

### 40.3.2  vbmeta 镜像格式

vbmeta 镜像是核心数据结构。来自 `external/avb/libavb/avb_vbmeta_image.h`：

```c
/* Size of the vbmeta image header. */
#define AVB_VBMETA_IMAGE_HEADER_SIZE 256

/* Magic for the vbmeta image header. */
#define AVB_MAGIC "AVB0"
#define AVB_MAGIC_LEN 4
```

该镜像由三个块组成：

```
+-----------------------------------------+
| Header data - fixed size (256 bytes)    |
+-----------------------------------------+
| Authentication data - variable size     |
+-----------------------------------------+
| Auxiliary data - variable size          |
+-----------------------------------------+
```

来自源代码的头结构：

```c
typedef struct AvbVBMetaImageHeader {
  /*   0: Four bytes equal to "AVB0" (AVB_MAGIC). */
  uint8_t magic[AVB_MAGIC_LEN];

  /*   4: The major version of libavb required for this header. */
  uint32_t required_libavb_version_major;
  /*   8: The minor version of libavb required for this header. */
  uint32_t required_libavb_version_minor;

  /*  12: The size of the signature block. */
  uint64_t authentication_data_block_size;
  /*  20: The size of the auxiliary data block. */
  uint64_t auxiliary_data_block_size;

  /*  28: The verification algorithm used. */
  uint32_t algorithm_type;

  /*  32: Offset into the "Authentication data" block of hash data. */
  uint64_t hash_offset;
  /*  40: Length of the hash data. */
  uint64_t hash_size;

  /*  48: Offset into the "Authentication data" block of signature data. */
  uint64_t signature_offset;
  /*  56: Length of the signature data. */
  uint64_t signature_size;

  /*  64: Offset into the "Auxiliary data" block of public key data. */
  uint64_t public_key_offset;
  /*  72: Length of the public key data. */
  uint64_t public_key_size;

  /* 112: The rollback index for rollback protection. */
  uint64_t rollback_index;

  /* 120: Flags from the AvbVBMetaImageFlags enumeration. */
  uint32_t flags;

  /* 124: The location of the rollback index. */
  uint32_t rollback_index_location;

  /* 128: The release string from avbtool. */
  uint8_t release_string[AVB_RELEASE_STRING_SIZE];

  /* 176: Padding to ensure struct is size 256 bytes. */
  uint8_t reserved[80];
} AVB_ATTR_PACKED AvbVBMetaImageHeader;
```

### 40.3.3  验证结果码

验证会产生若干结果之一，定义于同一头文件中：

```c
typedef enum {
  AVB_VBMETA_VERIFY_RESULT_OK,
  AVB_VBMETA_VERIFY_RESULT_OK_NOT_SIGNED,
  AVB_VBMETA_VERIFY_RESULT_INVALID_VBMETA_HEADER,
  AVB_VBMETA_VERIFY_RESULT_UNSUPPORTED_VERSION,
  AVB_VBMETA_VERIFY_RESULT_HASH_MISMATCH,
  AVB_VBMETA_VERIFY_RESULT_SIGNATURE_MISMATCH,
} AvbVBMetaVerifyResult;
```

引导加载程序还必须验证嵌入的公钥是否与已知的受信任密钥匹配。正如源代码注释所强调的：

> 非常重要：即使返回 `AVB_VBMETA_VERIFY_RESULT_OK`，你仍然需要检查镜像中嵌入的公钥是否与已知密钥匹配！

### 40.3.4  插槽验证

用于验证完整插槽的高层 API 是 `avb_slot_verify()`，来自 `external/avb/libavb/avb_slot_verify.h`：

```c
AvbSlotVerifyResult avb_slot_verify(
    AvbOps* ops,
    const char* const* requested_partitions,
    const char* ab_suffix,
    AvbSlotVerifyFlags flags,
    AvbHashtreeErrorMode hashtree_error_mode,
    AvbSlotVerifyData** out_data);
```

结果码指示任何失败的性质：

```c
typedef enum {
  AVB_SLOT_VERIFY_RESULT_OK,
  AVB_SLOT_VERIFY_RESULT_ERROR_OOM,
  AVB_SLOT_VERIFY_RESULT_ERROR_IO,
  AVB_SLOT_VERIFY_RESULT_ERROR_VERIFICATION,
  AVB_SLOT_VERIFY_RESULT_ERROR_ROLLBACK_INDEX,
  AVB_SLOT_VERIFY_RESULT_ERROR_PUBLIC_KEY_REJECTED,
  AVB_SLOT_VERIFY_RESULT_ERROR_INVALID_METADATA,
  AVB_SLOT_VERIFY_RESULT_ERROR_UNSUPPORTED_VERSION,
  AVB_SLOT_VERIFY_RESULT_ERROR_INVALID_ARGUMENT
} AvbSlotVerifyResult;
```

在 `external/avb/libavb/avb_slot_verify.c` 中的实现定义了关键常量：

```c
/* Maximum number of partitions that can be loaded with avb_slot_verify(). */
#define MAX_NUMBER_OF_LOADED_PARTITIONS 32

/* Maximum number of vbmeta images that can be loaded. */
#define MAX_NUMBER_OF_VBMETA_IMAGES 32

/* Maximum size of a vbmeta image - 64 KiB. */
#define VBMETA_MAX_SIZE (64 * 1024)
```

### 40.3.5  链分区描述符

大型系统将 vbmeta 分散到多个分区。链分区描述符指向另一个分区的 vbmeta，从而形成验证树。来自 `external/avb/libavb/avb_chain_partition_descriptor.h`：

```c
typedef struct AvbChainPartitionDescriptor {
  AvbDescriptor parent_descriptor;
  uint32_t rollback_index_location;
  uint32_t partition_name_len;
  uint32_t public_key_len;
  uint32_t flags;
  uint8_t reserved[60];
} AVB_ATTR_PACKED AvbChainPartitionDescriptor;
```

例如，这允许 `vendor_boot` 分区拥有自己的签名密钥和回滚索引，独立于主 vbmeta。

### 40.3.6  回滚保护

每个 vbmeta 镜像包含一个 `rollback_index`（单调递增计数器）。引导加载程序将可接受的最小回滚索引存储在防篡改存储（通常是 RPMB 或基于熔丝）中。如果攻击者试图刷入旧版（有漏洞）镜像：

1. 旧镜像的回滚索引低于存储的值。
2. `avb_slot_verify()` 返回 `AVB_SLOT_VERIFY_RESULT_ERROR_ROLLBACK_INDEX`。
3. 引导加载程序拒绝启动该镜像。

最多有 32 个回滚索引位置：

```c
#define AVB_MAX_NUMBER_OF_ROLLBACK_INDEX_LOCATIONS 32
```

### 40.3.7  AVB 页脚

对于同时包含镜像数据和 vbmeta 的分区，vbmeta 附加在镜像之后，分区末尾的页脚指向它。来自 `external/avb/libavb/avb_footer.h`：

```c
#define AVB_FOOTER_MAGIC "AVBf"
#define AVB_FOOTER_SIZE 64

typedef struct AvbFooter {
  uint8_t magic[AVB_FOOTER_MAGIC_LEN];
  uint32_t version_major;
  uint32_t version_minor;
  uint64_t original_image_size;
  uint64_t vbmeta_offset;
  uint64_t vbmeta_size;
  uint8_t reserved[28];
} AVB_ATTR_PACKED AvbFooter;
```

### 40.3.8  用于运行时保护的 dm-verity

没有运行时完整性检查的验证启动是不完整的。对于只读分区（system、vendor、product），AVB 设置 **dm-verity** —— 一个 Linux 设备映射器目标，它在读取时根据 Merkle 树哈希验证每个磁盘块。

哈希树错误模式决定了检测到损坏时的行为：

```c
typedef enum {
  AVB_HASHTREE_ERROR_MODE_RESTART_AND_INVALIDATE,
  AVB_HASHTREE_ERROR_MODE_RESTART,
  AVB_HASHTREE_ERROR_MODE_EIO,
  AVB_HASHTREE_ERROR_MODE_LOGGING,
  AVB_HASHTREE_ERROR_MODE_MANAGED_RESTART_AND_EIO,
  AVB_HASHTREE_ERROR_MODE_PANIC
} AvbHashtreeErrorMode;
```

在生产环境中，通常使用 `RESTART_AND_INVALIDATE`：设备会使损坏的插槽失效并重启，如果可用则回退到另一个 A/B 插槽。

### 40.3.9  锁定与解锁的引导加载程序

| 状态 | 行为 |
|-------|----------|
| **锁定（Locked）** | 仅启动使用 OEM 密钥签名的镜像。验证失败则无法启动。 |
| **解锁（Unlocked）** | 验证仍然运行，但允许失败。设置 `ALLOW_VERIFICATION_ERROR` 标志。显示橙色警告屏幕。 |

```c
typedef enum {
  AVB_SLOT_VERIFY_FLAGS_NONE = 0,
  AVB_SLOT_VERIFY_FLAGS_ALLOW_VERIFICATION_ERROR = (1 << 0),
  AVB_SLOT_VERIFY_FLAGS_RESTART_CAUSED_BY_HASHTREE_CORRUPTION = (1 << 1),
  AVB_SLOT_VERIFY_FLAGS_NO_VBMETA_PARTITION = (1 << 2),
} AvbSlotVerifyFlags;
```

当设备解锁时：

1. 所有用户数据被擦除（恢复出厂设置）。
2. 引导加载程序每次启动都显示警告。
3. 认证证书包含解锁状态，因此依赖方（银行、企业 MDM）知道设备可能已被攻陷。

### 40.3.10  验证实现

`avb_slot_verify.c` 中的实际验证逻辑遵循一种谨慎的模式：加载并检查每个分区：

```c
// From external/avb/libavb/avb_slot_verify.c

static inline bool result_should_continue(AvbSlotVerifyResult result) {
  switch (result) {
    case AVB_SLOT_VERIFY_RESULT_ERROR_OOM:
    case AVB_SLOT_VERIFY_RESULT_ERROR_IO:
    case AVB_SLOT_VERIFY_RESULT_ERROR_INVALID_METADATA:
    case AVB_SLOT_VERIFY_RESULT_ERROR_UNSUPPORTED_VERSION:
    case AVB_SLOT_VERIFY_RESULT_ERROR_INVALID_ARGUMENT:
      return false;

    case AVB_SLOT_VERIFY_RESULT_OK:
    case AVB_SLOT_VERIFY_RESULT_ERROR_VERIFICATION:
    case AVB_SLOT_VERIFY_RESULT_ERROR_ROLLBACK_INDEX:
    case AVB_SLOT_VERIFY_RESULT_ERROR_PUBLIC_KEY_REJECTED:
      return true;
  }
  return false;
}
```

该函数决定当设置了 `ALLOW_VERIFICATION_ERROR`（解锁的引导加载程序）时是否应继续验证。致命错误（OOM、IO、错误元数据）总是中止，但与验证相关的错误允许继续，以便解锁设备仍可启动。

每个分区的验证流程：

```mermaid
flowchart TD
    A[Load vbmeta from partition] --> B{Footer present?}
    B -->|Yes| C[Read footer to find vbmeta offset]
    B -->|No| D[Read from start of partition]
    C --> E[Load vbmeta data]
    D --> E
    E --> F[avb_vbmeta_image_verify]
    F --> G{Magic == AVB0?}
    G -->|No| H[INVALID_VBMETA_HEADER]
    G -->|Yes| I{Version supported?}
    I -->|No| J[UNSUPPORTED_VERSION]
    I -->|Yes| K[Compute hash of header + aux data]
    K --> L{Hash matches?}
    L -->|No| M[HASH_MISMATCH]
    L -->|Yes| N[Verify RSA signature]
    N --> O{Signature valid?}
    O -->|No| P[SIGNATURE_MISMATCH]
    O -->|Yes| Q[Check public key against trusted set]
    Q --> R{Key trusted?}
    R -->|No| S[PUBLIC_KEY_REJECTED]
    R -->|Yes| T[Check rollback index]
    T --> U{Index >= stored?}
    U -->|No| V[ERROR_ROLLBACK_INDEX]
    U -->|Yes| W[Parse descriptors]
    W --> X[Process hash/hashtree descriptors]
    X --> Y[RESULT_OK]
```

### 40.3.11  描述符类型

AVB 使用几种描述符类型来描述分区：

| 描述符 | 用途 |
|-----------|---------|
| **哈希（Hash）** | 存储整个分区（boot、dtbo）的哈希值 |
| **哈希树（Hashtree）** | 存储 Merkle 树的根哈希值（system、vendor） |
| **内核命令行（Kernel Cmdline）** | 向内核命令行添加参数 |
| **链分区（Chain Partition）** | 指向另一个分区的 vbmeta |
| **属性（Property）** | 存储键值对 |

哈希描述符用于小分区，在使用前可以验证整个镜像。哈希树描述符用于大分区，需要逐块验证（dm-verity）。

### 40.3.12  dm-verity Merkle 树

用于 dm-verity 的 Merkle 树结构如下：

```
                    Root Hash (stored in vbmeta)
                    /                          \
            Hash(L1[0])                   Hash(L1[1])
           /          \                  /          \
    Hash(L0[0])  Hash(L0[1])    Hash(L0[2])  Hash(L0[3])
      |             |              |             |
   Block 0       Block 1       Block 2       Block 3
   (4096 B)      (4096 B)      (4096 B)      (4096 B)
```

当从磁盘读取任何块时：

1. 计算该块的哈希值（SHA-256）。
2. 在哈希树中根据其条目验证该哈希值。
3. 根据其父条目验证哈希树条目。
4. 该链一直向上到根哈希值。
5. 根哈希值在启动期间已由 AVB 验证。

如果任何块被篡改，则会检测到哈希不匹配，配置的错误模式决定响应（重启、EIO、记录日志、内核恐慌）。

### 40.3.13  avbtool 命令参考

`external/avb/avbtool.py` 中的 `avbtool.py` 脚本提供了构建时的工具：

| 命令 | 用途 |
|---------|---------|
| `make_vbmeta_image` | 创建一个独立的 vbmeta 镜像 |
| `add_hash_footer` | 向分区镜像添加哈希页脚 |
| `add_hashtree_footer` | 向分区镜像添加哈希树页脚 |
| `erase_footer` | 移除 AVB 页脚 |
| `info_image` | 显示镜像的 AVB 信息 |
| `extract_public_key` | 从私钥中提取公钥 |
| `calculate_vbmeta_digest` | 计算 vbmeta 镜像的摘要 |
| `resize_image` | 调整分区镜像大小 |
| `set_ab_metadata` | 设置 A/B 元数据 |

### 40.3.14  内核命令行参数

AVB 设置多个 `androidboot.vbmeta.*` 内核命令行参数：

- `androidboot.veritymode`：`enforcing`、`eio`、`disabled` 或 `logging`
- `androidboot.vbmeta.device_state`：`locked` 或 `unlocked`
- `androidboot.vbmeta.hash_alg`、`size`、`digest`：vbmeta 链的完整性
- `androidboot.vbmeta.invalidate_on_error`：重启并失效模式下为 `yes`
- `androidboot.vbmeta.avb_version`：AVB 库版本（例如 "1.0"）
- `androidboot.vbmeta.device`：vbmeta 分区的 PARTUUID
- `androidboot.vbmeta.public_key_digest`：签名公钥的 SHA-256
- `androidboot.veritymode.managed`：若使用托管的重启并 EIO 模式则为 `yes`

来自源代码文档：

```
androidboot.veritymode: This is set to 'disabled' if the
AVB_VBMETA_IMAGE_FLAGS_HASHTREE_DISABLED flag is set in top-level
vbmeta struct. Otherwise it is set to 'enforcing' if the
passed-in hashtree error mode is AVB_HASHTREE_ERROR_MODE_RESTART
or AVB_HASHTREE_ERROR_MODE_RESTART_AND_INVALIDATE, 'eio' if it's
set to AVB_HASHTREE_ERROR_MODE_EIO, and 'logging' if it's set to
AVB_HASHTREE_ERROR_MODE_LOGGING.
```

这些参数由 `init` 进程和 Android 框架消费，以确定设备的完整性状态并相应调整行为。

### 40.3.15  托管验证模式状态机

`MANAGED_RESTART_AND_EIO` 错误模式实现了一个状态机：

```mermaid
stateDiagram-v2
    [*] --> Restart: Default mode
    Restart --> EIO: dm-verity corruption detected, device restarts
    note right of EIO: RESTART_CAUSED_BY_HASHTREE_CORRUPTION flag set on next boot
    EIO --> Restart: New OS version detected, vbmeta digest changed

    note right of Restart
        Blocks corrupted data,
        restarts device
    end note

    note right of EIO
        Returns I/O errors to apps
        instead of restarting
    end note
```

这种设计防止了启动循环：如果损坏是持续的，设备会切换到 EIO 模式（向应用返回错误），而不是持续重启。显示红色警告屏幕通知用户。

### 40.3.16  与 A/B 更新的集成

AVB 与 A/B 更新系统紧密配合：

1. 验证并启动当前插槽（例如插槽 A）。
2. 在 A 运行时，OTA 更新应用于插槽 B。
3. 更新后，引导加载程序将活动插槽切换到 B。
4. AVB 验证插槽 B 的 vbmeta 和所有分区。
5. 如果验证成功，插槽 B 成为新的默认插槽。
6. 如果验证失败，引导加载程序回退到插槽 A。
7. 成功启动后，可以更新回滚索引以防止回滚到旧版本。
## 40.4 密钥存储（Keystore）与密钥铸造（KeyMint）

### 40.4.1 概述

Android 密钥存储（Keystore）系统提供硬件支持的密钥存储和加密操作。该实现历经多代演进：

| 代次 | 接口 | 起始版本 |
|-----------|-----------|-------|
| Keymaster 0.x | C HAL | Android 4.3 |
| Keymaster 1.0 | HIDL 1.0 | Android 6.0 |
| Keymaster 2.0 | HIDL 2.0 | Android 7.0 |
| Keymaster 3.0 | HIDL 3.0 | Android 8.0 |
| Keymaster 4.0 | HIDL 4.0 | Android 9 |
| **KeyMint 1.0** | **AIDL** | **Android 12** |
| KeyMint 2.0 | AIDL | Android 13 |
| KeyMint 3.0 | AIDL | Android 14 |

从 Keymaster 到 KeyMint 的过渡实现了从 HIDL 到 AIDL 的迁移，并在证明（attestation）、密钥升级和远程配置方面引入了改进。

### 40.4.2 Keystore2 架构

Keystore 2.0 服务使用 Rust 语言实现，位于 `system/security/keystore2/`。主库（`src/lib.rs`）暴露以下模块：

```rust
//! This crate implements the Android Keystore 2.0 service.

pub mod apc;
pub mod async_task;
pub mod authorization;
pub mod boot_level_keys;
pub mod database;
pub mod ec_crypto;
pub mod enforcements;
pub mod entropy;
pub mod error;
pub mod globals;
pub mod id_rotation;
pub mod key_parameter;
pub mod legacy_blob;
pub mod legacy_importer;
pub mod maintenance;
pub mod metrics;
pub mod metrics_store;
pub mod operation;
pub mod permission;
pub mod raw_device;
pub mod remote_provisioning;
pub mod security_level;
pub mod service;
pub mod shared_secret_negotiation;
pub mod utils;

mod attestation_key_utils;
mod audit_log;
mod gc;
mod km_compat;
mod super_key;
mod sw_keyblob;
mod watchdog_helper;
```

```mermaid
graph TB
    subgraph "Application"
        App[App using android.security.keystore]
    end

    subgraph "Framework"
        KSM["KeyStore Service<br/>system/security/keystore2"]
        DB["(SQLite Database<br/>Persistent key entries)"]
        BootDB["(Per-boot Database<br/>Grants)"]
    end

    subgraph "HAL Layer"
        KM["IKeyMintDevice<br/>AIDL HAL"]
        SC[ISecureClock]
        SS[ISharedSecret]
    end

    subgraph "Secure World"
        TA["KeyMint TA<br/>in TEE/StrongBox"]
    end

    App -->|Binder IPC| KSM
    KSM --> DB
    KSM --> BootDB
    KSM -->|Binder IPC| KM
    KSM -->|Binder IPC| SC
    KSM -->|Binder IPC| SS
    KM -->|TIPC / SMC| TA
```

### 40.4.3 安全等级

Keystore2 支持多种安全等级。`system/security/keystore2/src/security_level.rs` 中的 `KeystoreSecurityLevel` 结构体：

```rust
/// Implementation of the IKeystoreSecurityLevel Interface.
pub struct KeystoreSecurityLevel {
    security_level: SecurityLevel,
    keymint: Strong<dyn IKeyMintDevice>,
    hw_info: KeyMintHardwareInfo,
    km_uuid: Uuid,
    operation_db: OperationDb,
    rem_prov_state: RemProvState,
    id_rotation_state: IdRotationState,
}
```

三种安全等级如下：

| 等级 | 描述 |
|-------|-------------|
| `SOFTWARE` | 密钥存储在软件中（TEE 不可用） |
| `TRUSTED_ENVIRONMENT` | 密钥存储在 TEE（ARM TrustZone 等）中 |
| `STRONGBOX` | 密钥存储在专用安全元件中 |

### 40.4.4 数据库模块

数据库设计文档位于 `system/security/keystore2/src/database.rs`：

```rust
//! This is the Keystore 2.0 database module.
//! The database module provides a connection to the backing SQLite store.
//! We have two databases one for persistent key blob storage and one for
//! items that have a per boot life cycle.
//!
//! ## Persistent database
//! The persistent database has tables for key blobs. They are organized
//! as follows:
//! The `keyentry` table is the primary table for key entries. It is
//! accompanied by two tables for blobs and parameters.
//! Each key entry occupies exactly one row in the `keyentry` table and
//! zero or more rows in the tables `blobentry` and `keyparameter`.
//!
//! ## Per boot database
//! The per boot database stores items with a per boot lifecycle.
//! Currently, there is only the `grant` table in this database.
//! Grants are references to a key that can be used to access a key by
//! clients that don't own that key.
```

### 40.4.5 基于 SELinux 的访问控制

Keystore2 使用 SELinux 实现细粒度的访问控制。权限模块（`system/security/keystore2/src/permission.rs`）定义了 `keystore2_key` SELinux 类：

```rust
implement_class!(
    /// KeyPerm provides a convenient abstraction from the SELinux class
    /// `keystore2_key`.
    #[selinux(class_name = keystore2_key)]
    pub enum KeyPerm {
        /// Checked when convert_storage_key_to_ephemeral is called.
        #[selinux(name = convert_storage_key_to_ephemeral)]
        ConvertStorageKeyToEphemeral = ...,
        /// Checked when the caller tries to delete a key.
        #[selinux(name = delete)]
        Delete = ...,
        /// Checked when the caller tries to use a unique id.
        #[selinux(name = gen_unique_id)]
        GenUniqueId = ...,
        /// Checked when the caller tries to load a key.
        #[selinux(name = get_info)]
        GetInfo = ...,
        /// Checked when the caller attempts to grant a key to another uid.
        #[selinux(name = grant)]
        Grant = ...,
        /// Checked when the caller attempts to use Domain::BLOB.
        #[selinux(name = manage_blob)]
        ManageBlob = ...,
    }
);
```

这意味着每次密钥操作都会根据调用者的 SELinux 上下文进行检查，而不仅仅是其 UID。进程必须同时拥有正确的 UID（或有效的授权）和正确的 SELinux 权限。

### 40.4.6 强制模块

强制模块（`system/security/keystore2/src/enforcements.rs`）处理密钥操作的认证需求。密钥使用可要求：

- **用户认证（User authentication）** — 使用密钥前需要最近解锁（PIN、图案、密码或生物识别）。
- **每次操作认证（Per-operation authentication）** — 用户必须为每次单独的加密操作进行认证。
- **基于超时的认证（Timeout-based authentication）** — 认证在指定时间窗口内有效。
- **启动级密钥（Boot-level keys）** — 在特定启动阶段完成后变得不可访问的密钥。

```rust
#[derive(Debug)]
enum AuthRequestState {
    /// An outstanding per operation authorization request.
    OpAuth,
    /// An outstanding request for a timestamp token.
    TimeStamp(Mutex<Receiver<Result<TimeStampToken, Error>>>),
}

#[derive(Debug)]
struct AuthRequest {
    state: AuthRequestState,
    /// This need to be set to Some to fulfill an AuthRequestState::OpAuth.
    hat: Mutex<Option<HardwareAuthToken>>,
}
```

### 40.4.7 密钥证明（Key Attestation）

密钥证明向远程方证明密钥是在安全硬件内部生成的。证明链包含：

1. **证明证书（Attestation certificate）** — 由 TEE 的证明密钥签名，包含密钥的属性（算法、用途、认证需求）。
2. **中间证书（Intermediate certificate(s)）** — 将 TEE 的密钥链接到根证书。
3. **根证书（Root certificate）** — Google 硬件证明根证书或制造商根证书。

证明包含设备的已验证启动状态（`locked`/`unlocked`）和操作系统版本，使依赖方能做出信任决策。

### 40.4.8 操作生命周期（Operation Lifecycle）

Keystore2 使用明确定义的生命周期管理加密操作。来自 `system/security/keystore2/src/operation.rs`：

```rust
//! Operations implement the API calls update, finish, and abort.
//! Additionally, an operation can be dropped and pruned. The former
//! happens if the client deletes a binder to the operation object.
//! An existing operation may get pruned when running out of operation
//! slots and a new operation takes precedence.
//!
//! ## Operation Lifecycle
//! An operation gets created when the client calls
//! `IKeystoreSecurityLevel::create`.
//! It may receive zero or more update request. The lifecycle ends when:
//!  * `update` yields an error.
//!  * `finish` is called.
//!  * `abort` is called.
//!  * The operation gets dropped.
//!  * The operation gets pruned.
```

操作修剪策略对于 TEE 资源有限的设备非常重要。当请求新操作但所有槽位已满时：

```mermaid
sequenceDiagram
    participant App as New App
    participant KS2 as Keystore2
    participant DB as OperationDb
    participant TEE as KeyMint TA

    App->>KS2: createOperation()
    KS2->>DB: Check available slots
    DB->>KS2: All slots full
    KS2->>DB: Find least-recently-used operation
    DB->>KS2: Operation from older app
    KS2->>TEE: Abort pruned operation
    TEE->>KS2: Operation freed
    KS2->>TEE: Begin new operation
    TEE->>KS2: Operation handle
    KS2->>App: CreateOperationResponse
```

### 40.4.9 超级密钥与用户认证

超级密钥模块（`system/security/keystore2/src/super_key.rs`）管理保护每个用户 Keystore 数据的密钥。超级加密有多种类型：

```rust
/// Encryption algorithm used by a particular type of superencryption key
pub enum SuperEncryptionAlgorithm {
    /// Symmetric encryption with AES-256-GCM
    Aes256Gcm,
    /// Asymmetric encryption with ECDH P-521
    EcdhP521,
}

/// Specify which keys should be wiped given a particular user's UserSuperKeys
pub enum WipeKeyOption {
    /// Wipe unlocked_device_required_symmetric/private and biometric_unlock keys
    PlaintextAndBiometric,
    /// Wipe only unlocked_device_required_symmetric/private keys
    PlaintextOnly,
}
```

生物识别解锁超时经过精心调整：

```rust
/// Allow up to 15 seconds between the user unlocking using a biometric, and
/// the auth token being used to unlock in
/// [`SuperKeyManager::try_unlock_user_with_biometric`].
/// This seems short enough for security purposes, while long enough that even
/// the very slowest device will present the auth token in time.
const BIOMETRIC_AUTH_TIMEOUT_S: i32 = 15; // seconds
```

### 40.4.10 密钥垃圾回收（Key Garbage Collection）

密钥垃圾回收器（`system/security/keystore2/src/gc.rs`）处理密钥材料的安全删除：

```rust
//! This module implements the key garbage collector.
//! The key garbage collector has one public function `notify_gc()`.
//! This will create a thread on demand which will query the database
//! for unreferenced key entries, optionally dispose of sensitive key
//! material appropriately, and then delete the key entry from the
//! database.
```

删除密钥时：

1. 数据库条目被标记为待删除。
2. GC 线程被唤醒。
3. 如果密钥有硬件支持的 blob，则会调用 HAL 从 TEE 中删除该 blob。
4. 数据库条目和所有关联的 blob 被移除。
5. 底层存储块被覆写（安全丢弃）。

### 40.4.11 远程密钥配置（RKP）

从 Android 12 开始，设备支持远程密钥配置。不再在工厂烧录证明密钥，而是在设备通过完整性检查后，从 Google 后端配置密钥。相关模块：

```
system/security/keystore2/src/remote_provisioning.rs
system/security/keystore2/rkpd_client/
```

优点：

- 消除了工厂密钥注入基础设施。
- 支持大规模密钥轮换和撤销。
- 降低了密钥泄露的影响范围。

Keystore2 在 `RemProvState::get_rkpd_attestation_key_and_certs`（`system/security/keystore2/src/remote_provisioning.rs`）中决定是否通过 RKP 路由证明。仅对绑定到应用域的**非对称密钥**（`is_asymmetric_key`）尝试 RKP，且仅当设备上实际启用了 RKP 时。Android 17 引入的强化细节见第 40.10.5 节。

上述 Keystore2 逻辑仅是消费者。与 RKP 后端通信、生成证书签名请求以及缓存签名密钥的工作属于另一个独立的 mainline 模块，下面介绍该模块。

#### 40.4.11.1 RKPD Mainline 模块

配置守护进程是 `com.android.rkpd` APEX，定义在 `packages/modules/RemoteKeyProvisioning` 中。APEX 清单（`apex/manifest.json`）将其命名为 `com.android.rkpd`，有效负载是 `app/` 下的 `rkpdapp` Android 应用（`com.android.rkpdapp`，在 `app/sysconfig/preinstalled-packages-com.android.rkpdapp.xml` 中注册为预安装）。将守护进程打包为 APEX 捆绑的应用，使得配置逻辑及其服务器协议可以通过网络推送更新，而无需完整的系统 OTA。

守护进程分为三部分：

| 部分 | 位置 | 角色 |
|-------|----------|------|
| `rkpdapp` | `app/src/com/android/rkpdapp/` | 配置应用：服务器协议、CSR 生成、密钥数据库 |
| system-server 垫片 | `system-server/src/android/security/rkp/service/` | `RegistrationProxy` / `RemotelyProvisionedKey`，Keystore2 及其他调用者绑定的进程内 API |
| 注册工具 | `util/src/com/android/rkpdapp/` | `RkpRegistrationCheck`，配置状态的命令行检查 |

垫片的存在是因为 `rkpdapp` 不能自行托管系统服务，且需要 system_server 不允许执行的网络访问。正如 `system-server/README.md` 所解释的，system_server 托管一个可见的服务，并将每个调用代理给执行网络工作的 `rkpdapp` 进程。该应用在 `app/AndroidManifest.xml` 中暴露了两个组件：通过 `com.android.rkpdapp.IRemoteProvisioning` action 绑定的 `RemoteProvisioningService`，以及 `PeriodicProvisioner`，一个 WorkManager 的 `Worker`（`app/src/com/android/rkpdapp/provisioner/PeriodicProvisioner.java`），按计划补充密钥池。

当调用方请求注册时，`RemoteProvisioningService.getRegistration`（`app/src/com/android/rkpdapp/service/RemoteProvisioningService.java`）首先拒绝未配置配置 URL（`Settings.getDefaultUrl` 为空）的请求，并将 binder 限制为系统 UID 和自身。然后，它通过 `ServiceManagerInterface` 解析命名的 `IRemotelyProvisionedComponent`，并返回由 `RegistrationBinder` 支持的 `IRegistration`。

#### 40.4.11.2 配置往返流程

`Provisioner.provisionKeys`（`app/src/com/android/rkpdapp/provisioner/Provisioner.java`）驱动与两个协作者的端到端流程：`SystemInterface`（包装 KeyMint `IRemotelyProvisionedComponent` HAL）和 `ServerInterface`（使用 HTTP 与 RKP 后端通信，位于 `app/src/com/android/rkpdapp/interfaces/`）。

HAL 侧生成原始材料。`SystemInterface.generateKey` 调用 `IRemotelyProvisionedComponent.generateEcdsaP256KeyPair`，返回一个 `MacedPublicKey`（由主机永远看不到的设备私钥 MAC 过的公钥）。然后将一批这样的密钥传递给 `SystemInterface.generateCsr`，该函数调用 `generateCertificateRequestV2`（v3 HAL 路径）或较旧的 `generateCertificateRequest` 加上 `DeviceInfo` / `ProtectedData`（v1），生成 CBOR 格式的证书签名请求。

服务器侧在 `ServerInterface` 中定义了两个 HTTP 操作：

1. `fetchGeek` GET `:fetchEekChain`，检索 Google 端点加密密钥链（GEEK）和一个挑战。GEEK 链是 CSR 加密的对象，用于将请求绑定到真正的后端。
2. `requestSignedCertificates` 将 CSR POST 到 `:signCertificates`，后端为每个配置的密钥返回 X.509 证书链。

`Provisioner` 将签名密钥存储在 Room 数据库（`app/src/com/android/rkpdapp/database/`，`ProvisionedKeyDao` / `ProvisionedKey`）中，以所属的 `IRemotelyProvisionedComponent` 和过期时间作为键，这样 Keystore2 之后可以从池中提取预证明的密钥，而无需新的网络往返。`WidevineProvisioner` 为 Widevine DRM 组件重用相同的机制。

```mermaid
sequenceDiagram
    participant KS as "Keystore2 (rkpd_client)"
    participant SS as "system_server shim (RegistrationProxy)"
    participant APP as "rkpdapp (Provisioner)"
    participant HAL as "IRemotelyProvisionedComponent (KeyMint HAL)"
    participant SRV as "RKP backend"
    KS->>SS: getRegistration(irpcName)
    SS->>APP: bind IRemoteProvisioning
    APP->>HAL: generateEcdsaP256KeyPair()
    HAL-->>APP: MacedPublicKey[]
    APP->>SRV: GET :fetchEekChain (GEEK + challenge)
    SRV-->>APP: GEEK chain
    APP->>HAL: generateCertificateRequestV2(keys, challenge)
    HAL-->>APP: CSR (CBOR)
    APP->>SRV: POST :signCertificates (CSR)
    SRV-->>APP: X.509 cert chains
    APP->>APP: store in ProvisionedKey DB
    KS->>SS: getKey() draws pooled key + chain
```

行为由 `flags/rkpd_flags.aconfig`（`com.android.rkpd.flags`）中的 aconfig 标志控制，包括 `enable_feedback_loop`（通过 `ConfirmCertificates` 向服务器报告证书使用情况）、`report_device_reset` 和 `enable_widevine_multiple_round_trips`。可能重写返回链的后处理以及 Keystore2 侧的限流和并发上限是独立的，在第 40.10.5 节和第 40.10.6 节中介绍。

### 40.4.12 KeyMint AIDL 接口

KeyMint HAL 在 `hardware/interfaces/security/keymint/aidl/` 中使用 AIDL 定义。主要的 AIDL 文件包括：

| 文件 | 用途 |
|------|---------|
| `IKeyMintDevice.aidl` | 主设备接口（generateKey, importKey, begin） |
| `IKeyMintOperation.aidl` | 每次操作的接口（update, finish, abort） |
| `SecurityLevel.aidl` | TEE、StrongBox、软件（Software）等级 |
| `Algorithm.aidl` | RSA、EC、ML_DSA、AES、HMAC、3DES |
| `MlDsaVariant.aidl` | 后量子 ML-DSA-65 / ML-DSA-87 选择器（Android 17） |
| `KeyCharacteristics.aidl` | 从 generateKey 返回的密钥属性 |
| `KeyCreationResult.aidl` | 密钥 blob + 属性 + 证书 |
| `HardwareAuthToken.aidl` | 认证令牌结构 |
| `Tag.aidl` | 密钥参数标签（PURPOSE、ALGORITHM、KEY_SIZE、ML_DSA_VARIANT 等） |
| `ErrorCode.aidl` | 详细错误代码（包括 UNSUPPORTED_ML_DSA_VARIANT） |

`Algorithm.aidl` 在 Android 17 中增加了 `ML_DSA = 4` 值，首次将后量子密钥类型引入 HAL；完整介绍见第 40.10 节。

`IKeyMintDevice` 接口定义了以下核心操作：

```
interface IKeyMintDevice {
    KeyMintHardwareInfo getHardwareInfo();
    void addRngEntropy(in byte[] data);
    KeyCreationResult generateKey(in KeyParameter[] keyParams,
                                  in AttestationKey attestationKey);
    KeyCreationResult importKey(in KeyParameter[] keyParams,
                                in KeyFormat keyFormat,
                                in byte[] keyData,
                                in AttestationKey attestationKey);
    KeyCreationResult importWrappedKey(in byte[] wrappedKeyData,
                                       in byte[] wrappingKeyBlob,
                                       in byte[] maskingKey, ...);
    byte[] upgradeKey(in byte[] keyBlobToUpgrade,
                      in KeyParameter[] upgradeParams);
    void deleteKey(in byte[] keyBlob);
    void deleteAllKeys();
    void destroyAttestationIds();
    BeginResult begin(in KeyPurpose purpose,
                      in byte[] keyBlob,
                      in KeyParameter[] params,
                      in HardwareAuthToken authToken);
    void deviceLocked(in boolean passwordOnly,
                      in @nullable TimeStampToken timestampToken);
    void earlyBootEnded();
    ...
}
```

`deviceLocked` 在 `hardware/interfaces/security/keymint/aidl/android/hardware/security/keymint/IKeyMintDevice.aidl` 中被标记为 `@deprecated`：注释指出该方法“由于设计限制从未被使用过”，因此实现应返回 `ErrorCode::UNIMPLEMENTED`。因此，`TimeStampToken` 参数在此处是多余的。Android 17 中认证时间戳的实际来源在第 40.10.3 节中描述。

### 40.4.13 Keystore2 授权流程

密钥操作的授权流程涉及多层检查：

```mermaid
flowchart TD
    A[App calls generateKey/begin] --> B[Keystore2 receives Binder call]
    B --> C{"Check SELinux permission<br/>keystore2_key class"}
    C -->|Denied| D[Return PERMISSION_DENIED]
    C -->|Allowed| E{"Check UID-based ownership<br/>or grant"}
    E -->|Not owner, no grant| D
    E -->|Owner or valid grant| F{Key auth-bound?}
    F -->|No| G[Proceed to KeyMint TA]
    F -->|Yes| H{Valid HardwareAuthToken?}
    H -->|No| I[Return KEY_USER_NOT_AUTHENTICATED]
    H -->|Yes| J{Token recent enough?}
    J -->|No| I
    J -->|Yes| G
    G --> K[KeyMint TA processes request]
    K --> L{TA-level checks pass?}
    L -->|No| M[Return error code]
    L -->|Yes| N[Return result to app]
```

这种多层授权确保：

- SELinux 阻止未授权访问，即使来自 root 用户。
- UID 检查阻止跨应用的密钥访问。
- 认证绑定需要最近的用户认证。
- TEE 独立于框架执行自身的验证。

### 40.4.14 密钥导入与包装

Keystore2 支持将现有密钥导入硬件：

- **明文导入（Plain import）**：密钥材料发送到 TEE，TEE 将其用设备绑定密钥包装。原始明文密钥在传输过程中短暂存在。
- **包装导入（Wrapped import）**：密钥在离开源之前由传输密钥包装。TEE 在内部解包，因此明文密钥永远不会离开安全硬件之外。这用于批量密钥配置。

### 40.4.15 StrongBox

StrongBox 是一个专用的安全元件（SE），提供最高安全等级。与共享主 CPU 的 TEE 不同，StrongBox 使用独立的处理器，拥有自己的：

- CPU
- 安全存储
- 真随机数生成器
- 防篡改机制
- 独立时钟

StrongBox 支持 KeyMint 算法的一个子集，并且对于搭载 Android 9+ 启动的设备（针对某些密钥类型）是强制要求的。

---
## 40.5  TEE: Trusty

### 40.5.1  概述

Trusty 是谷歌的开源「可信执行环境（TEE）」操作系统。它在 ARM「信任区（TrustZone）」安全世界（或其他架构上的类似隔离机制）中与 Android 并行运行。源码树位于：

```
trusty/
  kernel/       - Trusty kernel (Little Kernel based)
  user/         - Userspace TAs (Trusted Applications)
  device/       - Device-specific configurations
  hardware/     - Hardware abstraction
  host/         - Host-side tools
  vendor/       - Vendor TAs
```

Android 端与 Trusty 通信的集成代码位于：

```
system/core/trusty/
  keymint/          - KeyMint HAL backed by Trusty
  keymaster/        - Legacy Keymaster HAL backed by Trusty
  gatekeeper/       - Gatekeeper HAL backed by Trusty
  storage/          - Secure storage proxy
  secretkeeper/     - SecretKeeper HAL for pVM secrets
  confirmationui/   - Protected Confirmation UI
  metrics/          - TEE metrics reporting
  libtrusty/        - IPC library for talking to Trusty
  libtrusty-rs/     - Rust bindings for libtrusty
```

### 40.5.2  TrustZone 架构

ARM TrustZone 将 SoC 划分为两个世界：

```mermaid
graph LR
    subgraph "Normal World (Android)"
        Linux[Linux Kernel]
        HAL[HAL Services]
        Apps[Applications]
    end

    subgraph "Secure World (Trusty)"
        TrustyKernel["Trusty Kernel<br/>Little Kernel based"]
        KM_TA[KeyMint TA]
        GK_TA[Gatekeeper TA]
        Storage_TA[Storage TA]
        CUI_TA[ConfirmationUI TA]
    end

    subgraph "Hardware"
        Monitor["Secure Monitor<br/>EL3"]
        TZASC["TrustZone ASC<br/>Memory Protection"]
    end

    Linux -->|SMC instruction| Monitor
    Monitor --> TrustyKernel
    HAL --> Linux
    TrustyKernel --> KM_TA
    TrustyKernel --> GK_TA
    TrustyKernel --> Storage_TA
    TrustyKernel --> CUI_TA
```

TrustZone 的关键特性：

- **硬件强制隔离**——正常世界物理上无法访问安全世界内存。「信任区地址空间控制器（TZASC）」会阻止所有正常世界总线事务访问安全内存区域。
- **SMC（安全监控模式调用）**——从正常世界进入安全世界的唯一入口。这是一个特权 ARM 指令，会陷入 EL3（安全监控器），然后调度到 Trusty 内核。
- **独立的地址空间**——Trusty 拥有自己的页表，与 Linux 的页表分离。

### 40.5.3  SMC 通信路径

```mermaid
sequenceDiagram
    participant App as Android App
    participant HAL as KeyMint HAL (Normal World)
    participant LibTrusty as libtrusty
    participant KernelDriver as Trusty IPC Driver (Linux kernel)
    participant Monitor as Secure Monitor (EL3)
    participant TrustyKernel as Trusty Kernel (Secure World)
    participant TA as KeyMint TA

    App->>HAL: generateKey() via Binder
    HAL->>LibTrusty: tipc_connect() + send()
    LibTrusty->>KernelDriver: ioctl(TIPC_IOC_CONNECT)
    KernelDriver->>Monitor: SMC instruction
    Monitor->>TrustyKernel: Dispatch to secure world
    TrustyKernel->>TA: Route to KeyMint TA
    TA->>TA: Generate key in secure memory
    TA->>TrustyKernel: Response
    TrustyKernel->>Monitor: Return to normal world
    Monitor->>KernelDriver: SMC return
    KernelDriver->>LibTrusty: ioctl returns
    LibTrusty->>HAL: Response bytes
    HAL->>App: KeyCreationResult via Binder
```

### 40.5.4  libtrusty——IPC 库

`libtrusty` 库（`system/core/trusty/libtrusty/trusty.c`）提供了用于连接 Trusty「可信应用（TA）」的正常世界接口。它支持两种传输机制：

1. **基于内核驱动程序的 TIPC**——使用 `/dev/trusty-ipc-dev0` 和 ioctl 调用。
2. **基于 VSOCK 的 TIPC**——适用于 Trusty 运行在单独虚拟机中的虚拟机环境。

```c
static bool use_vsock_connection = false;

static int tipc_vsock_connect(const char* type_cid_port_str,
                              const char* srv_name) {
    // Parse "STREAM:cid:port" or "SEQPACKET:cid:port"
    int fd = socket(AF_VSOCK, socket_type, 0);
    // Connect to the Trusty VM...
}
```

### 40.5.5  Trusty 中的 KeyMint HAL

Trusty KeyMint HAL（`system/core/trusty/keymint/src/keymint_hal_main.rs`）用 Rust 实现。它通过 TIPC 连接到 Trusty KeyMint TA：

```rust
const TRUSTY_KEYMINT_RUST_SERVICE_NAME: &str = "com.android.trusty.keymint";

impl SerializedChannel for TipcChannel {
    const MAX_SIZE: usize = 4000;
    fn execute(&mut self, serialized_req: &[u8]) -> binder::Result<Vec<u8>> {
        self.0.send(serialized_req).map_err(|e| { ... })?;
        let mut expect_more_msgs = true;
        let mut full_rsp = Vec::new();
        while expect_more_msgs {
            let mut recv_buf = Vec::new();
            self.0.recv(&mut recv_buf).map_err(|e| { ... })?;
            let current_rsp_content;
            (expect_more_msgs, current_rsp_content) = extract_rsp(&recv_buf)?;
            full_rsp.extend_from_slice(current_rsp_content);
        }
        Ok(full_rsp)
    }
}
```

主函数连接到 TA 并注册所有 HAL 服务：

```rust
fn inner_main() -> Result<(), HalServiceError> {
    // Create connection to the TA
    let connection =
        trusty::TipcChannel::connect(args.dev.as_str(),
                                     TRUSTY_KEYMINT_RUST_SERVICE_NAME)
            .map_err(|e| { ... })?;
    let tipc_channel = Arc::new(Mutex::new(TipcChannel(connection)));

    register_binder_services(&tipc_channel, ALL_HALS, SERVICE_INSTANCE)?;

    // Send the HAL service information to the TA
    send_hal_info(tipc_channel.lock().unwrap().deref_mut())?;

    binder::ProcessState::join_thread_pool();
    Ok(())
}
```

为 Keymaster 回滚状态等计数器提供支持的防篡改存储，由访问控制的 NVRAM HAL 建模。AOSP 在 `system/nvram/` 下提供了一个*参考*实现（`core/` 是可移植的参考逻辑；一个用户空间的“假”HAL 实现了完整的 API 接口以供演示，但正如其 README 所述，它不满足实际部署所需要的持久性和防篡改要求）——生产设备通过 RPMB 或 TEE 等硬件来支持这些 NVRAM 空间。

### 40.5.6  确认 UI

受保护确认（Confirmation UI）向用户显示一个无法被恶意软件伪造的可信提示。Trusty 实现位于 `system/core/trusty/confirmationui/`。

```cpp
class TrustyConfirmationUI : public BnConfirmationUI {
  public:
    ::ndk::ScopedAStatus
    promptUserConfirmation(
        const shared_ptr<IConfirmationResultCallback>& resultCB,
        const vector<uint8_t>& promptText,
        const vector<uint8_t>& extraData,
        const string& locale,
        const vector<UIOption>& uiOptions) override;

    ::ndk::ScopedAStatus
    deliverSecureInputEvent(
        const HardwareAuthToken& secureInputToken) override;

    ::ndk::ScopedAStatus abort() override;
};
```

安全世界中的 TA 直接（或通过安全显示路径）控制显示，确保正常世界的操作系统无法修改用户看到的内容。用户的确认由 TA 签名，生成一个 `HardwareAuthToken`，该令牌以密码学方式证明用户批准了显示的内容。

实际屏幕上的提示由一个小型、依赖少的 C++ 渲染引擎 libteeui（`system/teeui/libteeui/`）绘制。它使用捆绑的 FreeType 构建（`libft2.nodep`）对确认布局（文本标签、按钮和字体）进行光栅化，以便渲染器可以在资源受限的安全世界中运行，无需依赖正常世界的 UI 工具包。Trusty ConfirmationUI HAL 链接了该库的 `libteeui_hal_support` 变体（参见其在 `system/core/trusty/confirmationui/Android.bp` 中的 `static_libs`），该变体提供了核心渲染器周围的格式化消息和安全输入粘合代码。

### 40.5.7  SecretKeeper

SecretKeeper HAL（`system/core/trusty/secretkeeper/`）管理受保护虚拟机（pVM）的机密信息。它确保绑定到特定虚拟机身份的机密信息仅被释放给经过身份验证的虚拟机，从而支持 Android 虚拟化框架的安全模型。

### 40.5.8  Trusty 构建与配置

Trusty 设备配置位于 `trusty/device/` 和 `trusty/vendor/`。Android 端的构建集成由 `system/core/trusty/` 中的 makefile 处理：

- `trusty-base.mk`——Trusty 基础配置
- `trusty-storage-cf.mk`——Cuttlefish（模拟器）存储配置
- `trusty-storage.mk`——生产存储配置
- `trusty-keymint-apex.mk`——KeyMint 的 APEX 打包
- `trusty-keymint.mk`——KeyMint HAL 构建规则
- `trusty-test.mk`——测试配置

### 40.5.9  Trusty 内核架构

Trusty 内核基于 Little Kernel（LK），这是一个为资源受限环境设计的小型实时操作系统。关键特性：

- **微内核设计**——最小内核，包含 IPC、调度和内存管理。TA 作为用户空间进程运行。
- **基于能力的安全性**——TA 在构建时请求能力（存储访问、加密硬件等）。
- **无动态加载**——所有 TA 在启动时从签名映像加载。不允许运行时加载代码。
- **小 TCB**——可信计算基远小于 Linux，减少了攻击面。

### 40.5.10  Trusty 与其他 TEE 的对比

Android 支持多种 TEE 实现：

| TEE | 提供者 | 关键特性 |
|-----|--------|----------|
| **Trusty** | 谷歌（开源） | 基于 LK，参考实现 |
| **OP-TEE** | Linaro（开源） | Linux 风格 API，广泛用于单板计算机 |
| **QSEE** | 高通（专有） | 用于骁龙 SoC |
| **Kinibi** | Trustonic（专有） | 用于三星 Exynos、联发科 |
| **iTrustee** | 华为（专有） | 用于麒麟 SoC |

Android HAL 接口（KeyMint、Gatekeeper 等）与 TEE 无关。HAL 实现将 Android AIDL 接口转换为特定 TEE 的原生 API。这就是为什么 `system/core/trusty/keymint/` 专门为了 Trusty 而存在，而其他 TEE 厂商则提供自己的 HAL 实现。

### 40.5.11  TIPC 协议

Trusty IPC（TIPC）是一种基于消息的协议：

```mermaid
graph LR
    subgraph "Normal World"
        Client[Client Process]
        Driver[TIPC Kernel Driver]
    end

    subgraph "Shared Memory"
        Ring["Ring Buffer<br/>Message Queue"]
    end

    subgraph "Secure World"
        Dispatcher[TIPC Dispatcher]
        TA[Trusted Application]
    end

    Client -->|ioctl| Driver
    Driver -->|Write to shared memory| Ring
    Driver -->|SMC| Dispatcher
    Dispatcher -->|Read from shared memory| Ring
    Dispatcher -->|Deliver message| TA
    TA -->|Response to shared memory| Ring
    TA -->|SMC return| Driver
```

TIPC 通道具有以下属性：

- 最大消息大小为 4000 字节（如 KeyMint HAL 所示）。
- 超过此限制的消息会被拆分并重新组装。
- 通道由 Trusty 内核进行身份验证，内核知道正常世界调用者的身份。

### 40.5.12  安全存储

Trusty 存储代理（`system/core/trusty/storage/`）为 TA 提供持久存储。由于安全世界通常无法直接访问文件系统，该代理在正常世界中运行，并通过安全协议处理来自 TA 的存储请求：

```
Normal World                    Secure World
+------------------+            +------------------+
| Storage Proxy    |<-- TIPC -->| Storage TA       |
| (runs as daemon) |            | (in Trusty)      |
| Writes to        |            | Encrypts data    |
| /data/vendor/ss  |            | with TA-bound key|
+------------------+            +------------------+
```

数据在跨越到正常世界进行持久化之前，由 TA 进行加密和完整性保护。

### 40.5.13  针对 Android 桌面形态因子的 Trusty

Android 17 增加了一个针对“Android Desktop”设备类别的 Trusty 构建：将 Android 作为桌面操作系统运行在 PC 级别的 arm64 和 x86_64 硬件上。这是 TEE 中的一个形态因子信号，与桌面*窗口管理*（自由形式多窗口、桌面、窗口装饰）不同，后者位于 WindowManager 和 WMShell 中，并在第 22 章和第 23 章中介绍。Android 17 在此添加的是该硬件在安全世界中的启动代码，而不是任何窗口管理代码。

设备配置位于 `trusty/device/desktop/`（版权 2024）。公共包含文件 `trusty/device/desktop/common/desktop-inc.mk` 的标题是“Android Desktop 的 Trusty 构建通用配置”，两个项目树构建目标：`trusty/device/desktop/arm64/desktop-arm64/` 和 `trusty/device/desktop/x86_64/desktop-x86_64/`，每个都包含基础项目 makefile 以及 `_ext_boot`、`-test` 和 `-test-debug` 变体（例如 `project/desktop-x86_64.mk` 和 `project/desktop-arm64_ext_boot.mk`）。这些目标的 LK 内核平台粘合代码是 `trusty/kernel/platform/desktop/` 下的 Rust 代码。桌面 Trusty 镜像被签名并打包为 Trusty 虚拟机，而不是烧录到 TrustZone 安全世界中；Android 17 发布工具将此签名工具重命名为 `ResignTrustyVM`（桌面 Trusty VM 安装在 `vm/trusty_vm` 下，根据 `trusty/vendor/google/aosp/scripts/Android.bp`）。

此目标的受信任应用集中在 `trusty/user/desktop/app/` 下。该集合是桌面设备所需的安全栈：`gsc_svc` 是 Google 安全芯片（一种 Titan 级安全芯片）的服务；`pinweaver` 执行知识因子节流；`finger_guard` 保护指纹注册和匹配；`keymint_provisioning` 和 `keymint_strongbox` 提供 KeyMint 及其 StrongBox 安全等级；`secretkeeper` 和 `weaver` 提供第 40.5.7 节和第 40.14 节中所述的秘密存储原语；`hwbcc`、`hwkey` 和 `vm_rkp` 为虚拟机提供启动证书、硬件密钥和远程密钥预置支持。`gsc_svc` 应用服务于 `IGsc` AIDL 接口（`android.system.desktop.security.gsc.IGsc`，位于 `trusty/user/desktop/interface/gscd/`），其唯一方法 `transmit(byte[])` 将序列化的 TPM 2.0 命令转发到 GSC 固件并返回响应。其他桌面 AIDL 接口与其并列位于 `trusty/user/desktop/interface/` 下（`pinweaver`、`finger_guard`、`boot_params`、`keymint_provisioning`），并由 `trusty/user/desktop/lib/` 下的支持库（如 `gsc_svc_client`、`tpm_commands`、`keymint_access_policy` 和 `secretkeeper_secure_store`）支持。
## 40.6 门卫（Gatekeeper）与生物识别（Biometrics）

### 40.6.1 门卫（Gatekeeper）——PIN码/图案/密码验证

门卫（Gatekeeper）在可信执行环境（TEE）中验证用户的知识因素（PIN码、图案或密码）。Trusty 实现位于 `system/core/trusty/gatekeeper/`：

```cpp
class TrustyGateKeeperDevice : public BnGatekeeper {
  public:
    ::ndk::ScopedAStatus enroll(
        int32_t uid,
        const std::vector<uint8_t>& currentPasswordHandle,
        const std::vector<uint8_t>& currentPassword,
        const std::vector<uint8_t>& desiredPassword,
        GatekeeperEnrollResponse* _aidl_return) override;

    ::ndk::ScopedAStatus verify(
        int32_t uid,
        int64_t challenge,
        const std::vector<uint8_t>& enrolledPasswordHandle,
        const std::vector<uint8_t>& providedPassword,
        GatekeeperVerifyResponse* _aidl_return) override;

    ::ndk::ScopedAStatus deleteAllUsers() override;
    ::ndk::ScopedAStatus deleteUser(int32_t uid) override;
};
```

流程如下：

```mermaid
sequenceDiagram
    participant User
    participant LockSettings as LockSettingsService
    participant GK_HAL as Gatekeeper HAL
    participant TEE as Gatekeeper TA (in Trusty)
    participant Keystore as Keystore2

    User->>LockSettings: Enter PIN
    LockSettings->>LockSettings: Derive secret from PIN + salt
    LockSettings->>GK_HAL: verify(uid, challenge, handle, password)
    GK_HAL->>TEE: GK_VERIFY command via TIPC
    TEE->>TEE: Compare HMAC of password with enrolled handle
    alt Password matches
        TEE->>TEE: Generate HardwareAuthToken (HAT)
        TEE->>GK_HAL: HAT + auth token
        GK_HAL->>LockSettings: GatekeeperVerifyResponse with HAT
        LockSettings->>Keystore: addAuthToken(HAT)
        Keystore->>Keystore: Unlock auth-bound keys
    else Password wrong
        TEE->>TEE: Increment failure counter
        TEE->>GK_HAL: Error + retry timeout
        GK_HAL->>LockSettings: Failure response
    end
```

关键安全属性：

- **硬件节流**——TEE 在连续失败后强制执行指数增长的延迟（5 次失败后延迟 30 秒，等待时间翻倍）。正常世界无法绕过此机制。
- **按用户隔离**——每个用户有自己的已注册句柄，存储在 `/data/system_de/<userId>/gatekeeper/` 中。
- **挑战绑定（Challenge binding）**——验证挑战码防止重放攻击。

### 40.6.2 注册

注册期间，TEE 执行以下操作：

1. 接收新密码（或其派生值）。
2. 使用硬件绑定的密钥生成一个 HMAC。
3. 返回一个「密码句柄」——包含 HMAC 及元数据。
4. 框架存储该句柄；原始密码从不持久化。

对于密码更改，必须先验证旧密码（以防止具有物理访问权限的攻击者直接注册新密码）。

### 40.6.3 生物识别框架（Biometrics Framework）

Android 通过 `hardware/interfaces/biometrics/` 中的 HAL 接口支持多种生物识别模态：

```
hardware/interfaces/biometrics/
  common/         - Shared types (ICancellationSignal, OperationContext)
  fingerprint/    - Fingerprint HAL
    aidl/         - AIDL interface definitions
    2.1/          - Legacy HIDL 2.1
    2.2/          - Legacy HIDL 2.2
    2.3/          - Legacy HIDL 2.3
  face/           - Face HAL
    aidl/         - AIDL interface definitions
    1.0/          - Legacy HIDL 1.0
```

### 40.6.4 指纹 HAL（Fingerprint HAL）

AIDL 指纹接口（`IFingerprint.aidl`）简洁且基于会话：

```java
@VintfStability
interface IFingerprint {
    SensorProps[] getSensorProps();

    ISession createSession(in int sensorId, in int userId,
                           in ISessionCallback cb);
}
```

`ISession` 接口定义了所有操作：

```java
@VintfStability
interface ISession {
    void generateChallenge();
    void revokeChallenge(in long challenge);
    ICancellationSignal enroll(in HardwareAuthToken hat);
    ICancellationSignal authenticate(in long operationId);
    ICancellationSignal detectInteraction();
    void enumerateEnrollments();
    void removeEnrollments(in int[] enrollmentIds);
    void getAuthenticatorId();
    void invalidateAuthenticatorId();
    void resetLockout(in HardwareAuthToken hat);
    void close();

    // For under-display sensors
    void onPointerDown(in int pointerId, in int x, in int y,
                       in float minor, in float major);
    void onPointerUp(in int pointerId);
    void onUiReady();
}
```

支持的传感器类型：

| 类型 | 描述 |
|------|------|
| `REAR` | 背面电容传感器 |
| `UNDER_DISPLAY_ULTRASONIC` | 屏下超声波传感器 |
| `UNDER_DISPLAY_OPTICAL` | 屏下光学传感器 |
| `POWER_BUTTON` | 集成在电源键中 |

### 40.6.5 传感器安全强度等级

生物识别传感器按强度分类：

| 强度（Strength） | 描述 | 能否解锁Keystore密钥？ |
|------------------|------|-------------------------|
| `CONVENIENCE` | 可欺骗；仅用于 UX 便利性 | 否 |
| `WEAK` | 较难欺骗，但无加密保证 | 否 |
| `STRONG` | 满足 CDD 要求；可生成 HAT | 是 |

只有 `STRONG` 等级的传感器才能生成用于解锁 Keystore 中认证绑定密钥的硬件认证令牌（HardwareAuthToken, HAT）。

### 40.6.6 硬件认证令牌（HardwareAuthToken, HAT）流程

```mermaid
flowchart TD
    A[User touches fingerprint sensor] --> B["Fingerprint TA<br/>matches template"]
    B --> C{Match?}
    C -->|Yes| D["TA generates HardwareAuthToken<br/>with HMAC using shared secret"]
    C -->|No| E["Report failure<br/>Increment lockout counter"]
    D --> F["HAL sends HAT to framework<br/>via onAuthenticationSucceeded"]
    F --> G["Framework forwards HAT<br/>to Keystore2"]
    G --> H["Keystore2 validates HAT HMAC<br/>using shared secret from<br/>ISharedSecret.computeSharedSecret"]
    H --> I["Auth-bound keys unlocked<br/>for the timeout duration"]
```

用于认证 HAT 的 HMAC 密钥通过 `ISharedSecret` 接口建立，所有 TEE 组件（KeyMint、门卫、生物识别）在开机时共同协商一个共享密钥。

### 40.6.7 锁定策略（Lockout Policy）

生物识别框架强制执行严格的锁定：

- 连续 5 次认证失败后：30 秒定时锁定。
- 持续失败后：锁定时间增加。
- 累计 20 次失败后：永久锁定（需要 PIN 码/图案/密码）。
- 锁定状态在重启后持续（存储在 TA 的安全存储中）。

来自 `ISession.aidl`：

```
Note that lockout states MUST persist after device reboots, HAL crashes, etc.

See the Android CDD section 7.3.10 for the full set of lockout and
rate-limiting requirements.
```

### 40.6.8 面部认证（Face Authentication）

面部 HAL（`hardware/interfaces/biometrics/face/aidl/`）遵循与指纹 HAL 类似的模式，但支持面部特有的功能：

- 注册类型：`DEFAULT` 与 `ACCESSIBILITY`（适用于无法正常移动头部的用户）。
- 多阶段注册：HAL 引导用户进行头部移动。
- 主动与被动感应：某些实现使用红外泛光照明器，另一些使用结构光深度相机。

### 40.6.9 认证流程对比

```mermaid
flowchart TD
    subgraph "PIN/Pattern/Password"
        U1[User enters credential] --> L1[LockSettingsService]
        L1 --> G1[Gatekeeper HAL]
        G1 --> T1[Gatekeeper TA in TEE]
        T1 --> HAT1[HardwareAuthToken]
        HAT1 --> KS1[Keystore2 unlocks keys]
    end

    subgraph "Fingerprint"
        U2[User touches sensor] --> F2[Fingerprint HAL]
        F2 --> T2[Fingerprint TA in TEE]
        T2 --> HAT2[HardwareAuthToken]
        HAT2 --> KS2[Keystore2 unlocks keys]
    end

    subgraph "Face"
        U3[User faces camera] --> FC3[Face HAL]
        FC3 --> T3[Face TA in TEE]
        T3 --> HAT3[HardwareAuthToken]
        HAT3 --> KS3[Keystore2 unlocks keys]
    end
```

三种认证方法产生相同的输出：一个 `HardwareAuthToken`，Keystore2 可以验证该令牌。这种统一设计意味着认证绑定的密钥无需知道使用了哪种认证方法——它们只需要一个有效的令牌即可。

### 40.6.10 共享密钥协商（Shared Secret Negotiation）

在开机时，所有与认证相关的 TA（KeyMint、门卫、指纹、面部）通过 `ISharedSecret` 接口协商一个共享的 HMAC 密钥：

1. 每个 TA 生成一个随机随机数并贡献出来。
2. `ISharedSecret.computeSharedSecret()` 方法组合所有随机数。
3. 所有 TA 使用 KDF 推导出相同的 HMAC 密钥。
4. 该密钥用于签名和验证硬件认证令牌。

如果任何一个 TA 被攻破，它无法伪造其他 TA 会接受的令牌，因为共享密钥依赖于所有 TA 的贡献。

### 40.6.11 生物识别提示（Biometric Prompt）

Android 的 `BiometricPrompt` API 为生物识别认证提供了统一的 UI。它处理以下事项：

- 选择最合适的可用生物识别模态。
- 显示一致的、由系统控制的 UI。
- 当生物识别失败时回退到 PIN 码/图案/密码。
- 跨模态管理锁定状态。
- 返回一个 `CryptoObject` 用于硬件绑定的认证。

BiometricPrompt 流程：

```mermaid
sequenceDiagram
    participant App
    participant BP as BiometricPrompt
    participant FW as BiometricService
    participant FP as Fingerprint HAL
    participant Face as Face HAL

    App->>BP: authenticate(CryptoObject, ...)
    BP->>FW: Request authentication
    FW->>FW: Choose available sensor(s)
    FW->>FP: authenticate(operationId)
    FW->>Face: authenticate(operationId)
    Note over FP,Face: Race between modalities
    alt Fingerprint first
        FP->>FW: onAuthenticationSucceeded(HAT)
        FW->>Face: cancel()
    else Face first
        Face->>FW: onAuthenticationSucceeded(HAT)
        FW->>FP: cancel()
    end
    FW->>BP: Authentication result + HAT
    BP->>App: onAuthenticationSucceeded(result)
```

---
## 40.7  App 沙箱（Sandbox）

### 40.7.1  按应用分配 UID（UID-per-App）隔离

每个已安装的应用都会获得一个唯一的 Linux UID。该 UID 在安装时由软件包管理器（Package Manager）分配，且永远不会改变。UID 构成了沙箱的基础：

```mermaid
graph TB
    subgraph "Linux Kernel"
        DAC[DAC: UID/GID checks]
        SEL[SELinux MAC checks]
        SEC[seccomp-BPF]
    end

    subgraph "App A (uid=10042)"
        A_Proc[Process]
        A_Data["/data/data/com.example.a/<br/>Owned by uid 10042"]
    end

    subgraph "App B (uid=10043)"
        B_Proc[Process]
        B_Data["/data/data/com.example.b/<br/>Owned by uid 10043"]
    end

    A_Proc -->|Allowed| A_Data
    A_Proc -->|Blocked by DAC| B_Data
    B_Proc -->|Allowed| B_Data
    B_Proc -->|Blocked by DAC| A_Data
```

应用数据目录的权限设置为 `0700`，并由应用的 UID 拥有，因此其他（非 root）进程无法读取或写入。

### 40.7.2  应用的 SELinux 域（Domain）

应用根据其 `targetSdkVersion` 和其他属性，运行在类型特定的 SELinux 域中。域分配由 `seapp_contexts` 驱动：

```
# From system/sepolicy/private/seapp_contexts

# System server
isSystemServer=true domain=system_server_startup

# Apps with targetSdkVersion >= 37
user=_app minTargetSdkVersion=37 domain=untrusted_app type=app_data_file levelFrom=all

# Apps with targetSdkVersion 34-36 / 32-33
user=_app minTargetSdkVersion=34 domain=untrusted_app_34 ...
user=_app minTargetSdkVersion=32 domain=untrusted_app_32 ...

# Apps with targetSdkVersion 30-31
user=_app minTargetSdkVersion=30 domain=untrusted_app_30 ...

# Isolated processes
user=_isolated domain=isolated_app ...
```

`untrusted_app` 域（`system/sepolicy/private/untrusted_app.te`）：

```te
###
### Untrusted apps.
###
### This file defines the rules for untrusted apps running with
### targetSdkVersion >= 37.
###

typeattribute untrusted_app coredomain;

app_domain(untrusted_app)
untrusted_app_domain(untrusted_app)
net_domain(untrusted_app)
bluetooth_domain(untrusted_app)
```

### 40.7.3  隔离进程（Isolated Processes）

`isolated_app` 域是限制最严格的：

```te
typeattribute isolated_app coredomain;

app_domain(isolated_app)
isolated_app_domain(isolated_app)
```

隔离进程：

- 无法直接访问网络（无 `net_domain`）。
- 默认情况下无法访问任何内容提供者（Content Provider）或服务。
- 无法读写任何文件，除非通过文件描述符显式传递。
- 每次运行使用唯一的 UID（从预留范围中分配）。

来自 `system/sepolicy/private/isolated_app.te`：

```te
# Allow access to network sockets received over IPC.
# New socket creation is not permitted.
allow isolated_app { ephemeral_app priv_app untrusted_app_all }:{
    tcp_socket udp_socket
} { rw_socket_perms_no_ioctl };

# b/32896414: Allow accessing sdcard file descriptors passed to
# isolated_apps by other processes. Open should never be allowed.
allow isolated_app { sdcard_type fuse media_rw_data_file }:file {
    read write append getattr lock map
};
```

### 40.7.4  seccomp-BPF 过滤（Filtering）

Android 对应用进程应用 seccomp-BPF（安全计算模式与伯克利包过滤）。这限制了应用可以进行的系统调用，甚至在查询 SELinux 之前就生效。

seccomp 过滤器由 Zygote 在进程专门化（specialization）过程中应用。被阻止的系统调用包括：

| 类别 | 示例 |
|------|------|
| **内核模块加载** | `init_module`、`finit_module`、`delete_module` |
| **原始 I/O** | `ioperm`、`iopl` |
| **进程跟踪** | `ptrace`（除非是可调试应用） |
| **命名空间操作** | `unshare`、`setns` |
| **时钟操作** | `clock_settime`、`settimeofday` |
| **挂载操作** | `mount`、`umount2` |
| **交换管理** | `swapon`、`swapoff` |
| **重启** | `reboot` |

被阻止的系统调用会导致进程终止（SIGKILL）或返回错误，具体取决于过滤规则。

### 40.7.5  命名空间隔离（Namespace Isolation）

从 Android 10 开始，应用进程使用 Linux 挂载命名空间（mount namespace）来进一步限制其对文件系统的视图：

- 每个应用拥有自己的挂载命名空间。
- 通过 FUSE 挂载的外部存储呈现每个应用特有的视图。
- `/proc/net` 被过滤，以对目标为 Android 10+ 的应用隐藏网络信息。

### 40.7.6  Zygote 专门化（Specialization）

Zygote 是所有应用进程的父进程。当启动一个应用时，Zygote 进行 fork，然后“专门化”子进程：

```mermaid
sequenceDiagram
    participant AM as ActivityManager
    participant Zygote
    participant Child as App Process

    AM->>Zygote: Fork request (via socket)
    Zygote->>Child: fork()
    Note over Child: Child process created
    Child->>Child: setuid(app_uid)
    Child->>Child: setgid(app_gid)
    Child->>Child: setgroups(supplementary_groups)
    Child->>Child: Apply seccomp-BPF filter
    Child->>Child: Set SELinux context (via setcon)
    Child->>Child: Set mount namespace
    Child->>Child: Drop capabilities
    Child->>Child: Close Zygote socket
    Child->>Child: Load application code
```

专门化过程中：

1. **设置 UID/GID** —— 设置为应用分配的 UID。
2. **设置补充组（Supplementary Groups）** —— 根据权限设置（例如，`inet` 组用于 INTERNET 权限，`media_rw` 用于存储访问）。
3. **应用 seccomp 过滤器** —— 限制可用的系统调用。
4. **SELinux 域转换（Domain Transition）** —— 从 `zygote` 转换到适当的应用域（例如 `untrusted_app`）。
5. **挂载命名空间** —— 创建隔离的挂载视图。
6. **丢弃能力（Capabilities）** —— 不保留任何 Linux 能力。
7. **关闭 Zygote 套接字** —— 子进程不能 fork 更多进程。

### 40.7.7  权限到组（Group）的映射

`INTERNET` 权限通过组成员身份在内核层强制执行。当授予该权限时，应用的进程会获得 `inet` 补充组（GID 3003），从而允许它创建 AF_INET/AF_INET6 套接字。内核的 `paranoid_networking` 特性限制仅有特定组中的进程才能创建套接字：

| 组 | GID | 权限 |
|----|-----|------|
| `inet` | 3003 | 网络套接字创建 |
| `net_raw` | 3004 | 原始套接字创建（ping） |
| `sdcard_rw` | 1015 | 外部存储写入 |
| `media_rw` | 1023 | 媒体存储写入 |

### 40.7.8  详细的 seccomp-BPF 策略

seccomp-BPF 过滤器按体系结构定义。对于 ARM64，策略阻止危险的系统调用，同时允许正常应用运行所需的数百个系统调用。过滤器结构：

```mermaid
flowchart TD
    A[Syscall from app process] --> B{syscall number in allowlist?}
    B -->|Yes| C[Allow syscall to proceed]
    B -->|No| D{syscall number in blocklist?}
    D -->|Yes| E[Return EPERM or SIGSYS]
    D -->|No| F{Architecture-specific handling}
    F --> G[Default: allow or block based on policy]
```

seccomp 策略文件位于：
```
bionic/libc/seccomp/
```

被阻止的系统调用示例及其安全理由：

| 系统调用 | 阻止理由 |
|---------|---------|
| `init_module` | 加载内核模块会导致彻底失控 |
| `delete_module` | 卸载安全模块 |
| `mount` | 挂载新文件系统可能绕过沙箱 |
| `umount2` | 卸载可能暴露原始块设备 |
| `ptrace` | 调试其他进程会泄露数据 |
| `unshare` | 命名空间操作可能逃脱沙箱 |
| `setns` | 进入其他命名空间 |
| `reboot` | 拒绝服务 |
| `swapon/swapoff` | 系统资源操作 |
| `settimeofday` | 时钟操作影响认证令牌 |
| `pivot_root` | 文件系统根目录操作 |
| `acct` | 进程记账控制 |
| `kexec_load` | 加载新内核 |

### 40.7.9  进程级隔离细节

每个应用进程具有以下隔离属性：

**文件描述符表**：从 Zygote 进行了 fork，但清除了敏感 FD。Zygote 套接字 FD 在 fork 后立即关闭。

**信号处理**：应用只能向同一应用（相同 UID）的进程发送信号，但 SIGCHLD（父进程通知）和信号 0（存在性检测）除外。

**内存保护**：应用进程具有 ASLR（地址空间布局随机化）、栈金丝雀（stack canaries）以及代码段仅可执行内存。

**资源限制**：调用 `setrlimit` 来限制：

- 最大文件描述符数量
- 最大栈大小
- 最大虚拟内存大小
- 核心转储大小（通常为零）

### 40.7.10  基于 Intent 的通信安全

应用主要通过 Intent 进行通信，并由 `system_server` 中介传递。Intent 传递的安全性检查：

1. **权限检查** —— 如果接收方声明了权限，发送方必须持有该权限。
2. **导出检查** —— 未导出的组件不能被外部应用访问。
3. **SELinux 检查** —— 必须允许 `binder_call` 权限才能进行 IPC。
4. **应用可见性** —— Android 11+ 限制应用之间基于清单中 `<queries>` 声明的可见性。

### 40.7.11  内容提供者（Content Provider）安全

内容提供者拥有自己的访问控制：

```xml
<provider
    android:name=".MyProvider"
    android:authorities="com.example.provider"
    android:exported="true"
    android:readPermission="com.example.READ"
    android:writePermission="com.example.WRITE">
    <path-permission
        android:path="/sensitive"
        android:readPermission="com.example.READ_SENSITIVE" />
</provider>
```

- `exported=false`（targetSdk >= 31 时的默认值）：仅同一应用可访问。
- `readPermission` / `writePermission`：分别设置读和写权限。
- `<path-permission>`：按路径设置权限，实现细粒度控制。
- URI 授权（URI grants）：对特定 URI 的临时一次性权限。

### 40.7.12  SDK 沙箱（SDK Sandbox）

Android 13 引入了 SDK 沙箱，这是一个独立的进程，用于运行广告和分析 SDK，与宿主应用隔离：

```
user=_sdksandbox domain=sdk_sandbox type=sdk_sandbox_data_file
```

SDK 沙箱使用自己的 UID 和 SELinux 域运行，防止 SDK 访问宿主应用的数据或其他敏感系统资源。

SDK 沙箱架构：

```mermaid
graph TB
    subgraph "App Process (uid=10042)"
        App[App Code]
        SDK_Client[SDK Client API]
    end

    subgraph "SDK Sandbox Process (uid=20042)"
        SDK_Runtime[SDK Runtime]
        AdSDK[Ad SDK Code]
        AnalyticsSDK[Analytics SDK]
    end

    subgraph "System"
        SS["SdkSandboxManager<br/>in system_server"]
    end

    App --> SDK_Client
    SDK_Client -->|Binder IPC| SS
    SS -->|Manages lifecycle| SDK_Runtime
    SDK_Runtime --> AdSDK
    SDK_Runtime --> AnalyticsSDK
    AdSDK -.->|Cannot access| App
```

SDK 沙箱的关键限制：

- 无法访问宿主应用的文件或 SharedPreferences。
- 网络访问受限。
- 无法读取设备标识符。
- 无法访问位置。
- 使用自己独立的存储区域运行。

### 40.7.13  应用克隆和配置文件安全

Android 通过多用户框架支持应用克隆（运行同一应用的两个实例）。每个克隆：

- 在不同用户空间中获取唯一的 UID。
- 拥有自己加密的 CE/DE 存储。
- 通过 SELinux MLS 类别进行隔离。
- 无法访问另一个克隆的数据。

### 40.7.14  WebView 隔离

WebView 内容运行在隔离的渲染器进程中：

```te
# WebView renderers use isolated_app domain
typeattribute isolated_app coredomain;
app_domain(isolated_app)
isolated_app_domain(isolated_app)
```

WebView 进程：

- 作为 `isolated_app` 运行，使用最严格的 SELinux 策略。
- 无法打开文件（仅使用传递的文件描述符）。
- 无法创建网络连接（仅使用传递的套接字）。
- 无法访问父应用的数据目录。
- 当 WebView 被销毁时，进程被杀死。

这确保了受感染的渲染器（例如通过浏览器漏洞）对设备的访问权限最小。
## 40.8  加密

### 40.8.1  基于文件的加密（File-Based Encryption, FBE）

FBE 在 Android 7.0 中引入，自 Android 10 起为强制要求，它使用不同的密钥加密不同的文件，使得每个用户的数据可以独立加密。实现在 `system/vold/FsCrypt.cpp` 中。

FBE 使用了内核原生的文件系统加密（fscrypt）支持：

```cpp
// system/vold/FsCrypt.cpp
#include <fscrypt/fscrypt.h>
#include <libdm/dm.h>
```

来自 `system/vold/FsCrypt.h` 的关键函数：

```cpp
bool fscrypt_initialize_systemwide_keys();
bool fscrypt_init_user0();
bool fscrypt_create_user_keys(userid_t user_id, bool ephemeral);
bool fscrypt_destroy_user_keys(userid_t user_id);
bool fscrypt_set_ce_key_protection(userid_t user_id,
                                   const std::vector<uint8_t>& secret);
bool fscrypt_unlock_ce_storage(userid_t user_id,
                               const std::vector<uint8_t>& secret);
bool fscrypt_lock_ce_storage(userid_t user_id);
bool fscrypt_prepare_user_storage(const std::string& volume_uuid,
                                  userid_t user_id, int flags);
```

### 40.8.2  FBE 密钥类别

FBE 为每个用户使用两类加密密钥：

```mermaid
graph TB
    subgraph "Device Encrypted (DE)"
        DE_Key["DE Key<br/>Available at boot"]
        DE_Data["/data/system_de/<userId>/<br/>/data/misc_de/<userId>/<br/>/data/vendor_de/<userId>/"]
    end

    subgraph "Credential Encrypted (CE)"
        CE_Key["CE Key<br/>Available after first unlock"]
        CE_Data["/data/system_ce/<userId>/<br/>/data/misc_ce/<userId>/<br/>/data/vendor_ce/<userId>/<br/>/data/data/ (user 0)"]
    end

    subgraph "Key Storage"
        KS["/data/misc/vold/user_keys/<br/>ce/<userId>/<br/>de/<userId>/"]
    end

    DE_Key --> DE_Data
    CE_Key --> CE_Data
    KS --> DE_Key
    KS --> CE_Key
```

| 密钥类别 | 何时解锁 | 保护内容 |
|-----------|----------|----------|
| **DE（设备加密，Device Encrypted）** | 设备启动时 | 闹钟、电话、无障碍设置 |
| **CE（凭据加密，Credential Encrypted）** | 用户输入凭据后 | 应用数据、联系人、消息 |

这种设计支持直接启动（Direct Boot）：设备可以在用户输入凭据之前启动并运行基本服务（闹钟、电话）。

### 40.8.3  FBE 密钥路径结构

加密密钥在 `/data/misc/vold/user_keys/` 下按目录层次组织。来自 `system/vold/FsCrypt.cpp`：

```cpp
const std::string device_key_dir =
    std::string() + DATA_MNT_POINT + fscrypt_unencrypted_folder;
const std::string device_key_path = device_key_dir + "/key";

const std::string user_key_dir =
    std::string() + DATA_MNT_POINT + "/misc/vold/user_keys";

const std::string systemwide_volume_key_dir =
    std::string() + DATA_MNT_POINT + "/misc/vold/volume_keys";
```

密钥目录布局：

```
/data/misc/vold/user_keys/
  ce/
    0/          # User 0 CE keys
      current/  # Currently active CE key
    10/         # User 10 CE keys
  de/
    0/          # User 0 DE keys
    10/         # User 10 DE keys
```

用于解析密钥路径的辅助函数：

```cpp
static std::string get_de_key_path(userid_t user_id) {
    return StringPrintf("%s/de/%d", user_key_dir.c_str(), user_id);
}

static std::string get_ce_key_directory_path(userid_t user_id) {
    return StringPrintf("%s/ce/%d", user_key_dir.c_str(), user_id);
}
```

内部状态跟踪使用映射表来管理已安装的加密策略：

```cpp
// The currently installed CE and DE keys for each user.
// Protected by VolumeManager::mCryptLock.
struct UserPolicies {
    EncryptionPolicy internal;
    std::map<std::string, EncryptionPolicy> adoptable;
};

std::map<userid_t, UserPolicies> s_ce_policies;
std::map<userid_t, UserPolicies> s_de_policies;
```

### 40.8.4  密钥派生与存储

来自 `system/vold/KeyStorage.cpp`：

```cpp
const KeyAuthentication kEmptyAuthentication{""};

static constexpr size_t AES_KEY_BYTES = 32;
static constexpr size_t GCM_NONCE_BYTES = 12;
static constexpr size_t GCM_MAC_BYTES = 16;
static constexpr size_t SECDISCARDABLE_BYTES = 1 << 14;

static const char* kHashPrefix_secdiscardable =
    "Android secdiscardable SHA512";
static const char* kHashPrefix_keygen =
    "Android key wrapping key generation SHA512";
```

密钥存储机制：

1. 生成一个随机的 256 位加密密钥。
2. 使用从以下项派生的密钥来包装该密钥：
   - 用户的凭据（对于 CE 密钥）
   - Keystore 中的硬件绑定密钥（绑定到设备）
   - 一个“安全可丢弃（secdiscardable）”的随机文件（16 KiB），当密钥不再需要时会被安全删除
3. 包装后的密钥存储在 `/data/misc/vold/user_keys/` 中。

### 40.8.5  加密密钥生命周期

```mermaid
stateDiagram-v2
    [*] --> Created: fscrypt_create_user_keys
    Created --> DE_Active: Device boots, DE key installed to kernel
    DE_Active --> CE_Active: User enters credential, fscrypt_unlock_ce_storage
    CE_Active --> CE_Locked: Device locks, fscrypt_lock_ce_storage
    CE_Locked --> CE_Active: User re-enters credential
    CE_Active --> Destroyed: User removed, fscrypt_destroy_user_keys
    DE_Active --> Destroyed: User removed
    Destroyed --> [*]
```

密钥安装过程使用内核的 fscrypt API：

1. 从存储中检索原始密钥（或硬件包装密钥）。
2. 使用 `FS_IOC_ADD_ENCRYPTION_KEY` 将密钥安装到内核的 fscrypt 密钥环中。
3. 内核返回一个密钥标识符。
4. 使用 `FS_IOC_SET_ENCRYPTION_POLICY` 将该标识符设置为目录的加密策略。
5. 内核透明地加密/解密文件内容。

### 40.8.6  元数据加密

元数据加密保护 FBE 未覆盖的文件系统元数据（文件名、权限、目录结构）。实现在 `system/vold/MetadataCrypt.cpp` 中：

```cpp
// Parsed from metadata options
struct CryptoOptions {
    struct CryptoType cipher = invalid_crypto_type;
    bool use_legacy_options_format = false;
    bool set_dun = true;
    bool use_hw_wrapped_key = false;
};

// The first entry in this table is the default crypto type.
constexpr CryptoType supported_crypto_types[] = {aes_256_xts, adiantum};
```

元数据加密使用 `dm-default-key`，这是一个设备映射器（device-mapper）目标，它使用单个密钥透明地加密写入底层块设备的所有数据。该密钥在启动时可用（不与凭据绑定），并在设备关机时保护静态数据。

支持的密码：

| 密码 | 性能 | 安全性 |
|--------|------------|----------|
| **AES-256-XTS** | 硬件加速时快速 | 标准选择 |
| **Adiantum** | 无硬件加速时快速 | 适用于没有 AES 指令的低端设备 |

### 40.8.7  全盘加密（Full-Disk Encryption, FDE）—— 遗留

FDE 是 FBE 之前的加密模型（Android 5.0-6.0）。它使用从用户凭据派生的单个密钥加密整个 `/data` 分区。FDE 存在明显的可用性问题：

- 用户在输入凭据之前，设备无法启动功能性服务。
- 不支持直接启动：在解锁前无法使用闹钟、电话和无障碍服务。
- 单个密钥泄露会导致所有数据暴露。

FDE 已弃用，搭载 Android 10+ 的新设备不再支持。

### 40.8.8  硬件包装密钥

对于具有内联加密引擎（常见于现代 SoC）的设备，密钥可以是“硬件包装”的：

1. 密钥在内联加密引擎内部生成。
2. 只有加密（“包装”）版本的密钥对软件可见。
3. 在 I/O 期间，内联加密引擎在内部解开密钥。

这意味着即使内核被攻破，也无法提取原始加密密钥。元数据加密中的 `use_hw_wrapped_key` 选项可启用此功能。

### 40.8.9  dm-default-key 实现

元数据加密使用 `dm-default-key` 设备映射器目标。来自 `system/vold/MetadataCrypt.cpp`，设置过程包括：

```cpp
static bool create_crypto_blk_dev(
    const std::string& dm_name,
    const std::string& blk_device,
    const KeyBuffer& key,
    const CryptoOptions& options,
    std::string* crypto_blkdev,
    uint64_t* nr_sec,
    bool is_userdata)
{
    if (!get_number_of_sectors(blk_device, nr_sec)) return false;
    // dm-default-key uses 4096-byte sectors
    *nr_sec &= ~7;

    KeyBuffer module_key;
    if (options.use_hw_wrapped_key) {
        if (!exportWrappedStorageKey(key, &module_key)) {
            LOG(ERROR) << "Failed to get ephemeral wrapped key";
            return false;
        }
    } else {
        module_key = key;
    }
    // ... set up dm-default-key target ...
}
```

元数据加密层位于文件系统和块设备之间：

```
Filesystem (ext4/f2fs)
        |
   dm-default-key (metadata encryption, AES-256-XTS)
        |
   Raw block device (/dev/block/by-name/userdata)
```

### 40.8.10  安全可丢弃（Secdiscardable）机制

一个独特的安全特性是“安全可丢弃文件”：

```cpp
static constexpr size_t SECDISCARDABLE_BYTES = 1 << 14;  // 16384 bytes

static const char* kHashPrefix_secdiscardable =
    "Android secdiscardable SHA512";
```

这个 16 KiB 的随机文件与每个密钥一起存储。其哈希值被混入密钥派生过程。当需要永久销毁一个密钥时：

1. 使用 `BLKDISCARD` 或 `FITRIM` ioctl 安全擦除该安全可丢弃文件。
2. 即使以某种方式恢复了加密的密钥 blob，由于丢失了安全可丢弃文件，该 blob 也变得无用。
3. 在闪存存储上，DISCARD 命令会告诉闪存控制器擦除物理块，使得恢复极为困难。

这提供了一种防御机制，防止通过取证恢复已删除的密钥。

### 40.8.11  使用用户凭据的 CE 密钥保护

当用户设置凭据（PIN、图案、密码）时，CE 密钥会受到从该凭据派生的密钥的保护。保护流程：

```mermaid
sequenceDiagram
    participant User
    participant LS as LockSettingsService
    participant GK as Gatekeeper
    participant Vold
    participant KS as Keystore

    User->>LS: Set new PIN "1234"
    LS->>GK: enroll(password_derived_secret)
    GK->>LS: Password handle
    LS->>LS: Store handle in /data/system/gatekeeper.pattern.key
    LS->>KS: Create synthetic password (SP)
    Note over KS: SP = random 256-bit value
    KS->>KS: Encrypt SP with credential-derived key
    KS->>KS: Store encrypted SP
    LS->>Vold: fscrypt_set_ce_key_protection(userId, SP)
    Vold->>Vold: Re-wrap CE key with SP
    Note over Vold: CE key now requires SP to unlock
```

解锁时：

```mermaid
sequenceDiagram
    participant User
    participant LS as LockSettingsService
    participant GK as Gatekeeper
    participant Vold

    User->>LS: Enter PIN "1234"
    LS->>GK: verify(password_derived_secret)
    GK->>LS: HardwareAuthToken
    LS->>LS: Use token + credential to decrypt SP
    LS->>Vold: fscrypt_unlock_ce_storage(userId, SP)
    Vold->>Vold: Unwrap CE key using SP
    Vold->>Vold: Install CE key to kernel fscrypt keyring
    Note over Vold: CE storage now accessible
```

### 40.8.12  加密架构图

```mermaid
graph TB
    subgraph "At Rest (Power Off)"
        Disk["/data partition<br/>Everything encrypted"]
    end

    subgraph "After Boot (Before Unlock)"
        MD["Metadata Encryption<br/>dm-default-key active"]
        DE_Unlocked["DE keys available<br/>DE storage readable"]
        CE_Locked["CE keys locked<br/>CE storage inaccessible"]
    end

    subgraph "After User Unlock"
        CE_Unlocked["CE keys unlocked<br/>All user data accessible"]
    end

    Disk -->|Boot| MD
    MD --> DE_Unlocked
    MD --> CE_Locked
    CE_Locked -->|User enters credential| CE_Unlocked
```

### 40.8.13  SecureBox 与可恢复密钥库

上述加密子系统（FBE、元数据加密、dm-default-key）保护的是设备上的**静态**数据。Android 还需要保护离开设备的密钥——最重要的是，当用户将锁屏保护密钥备份到远程存储以便在新设备上恢复时。`frameworks/base/libs/securebox/` 中的“SecureBox”库提供了可恢复密钥库用于端到端包装这些密钥的加密原语。

本小节将详解 SecureBox v2 的线路格式、为什么采用这种形式，以及 `RecoverableKeyStoreManager` 如何使用它。

#### SecureBox 是什么

`com.android.security.SecureBox` 是一个 461 行、无依赖的 Java 类，实现了基于 NIST P-256 椭圆曲线、AES-128-GCM 和 HKDF-SHA-256 的认证公钥+共享秘密混合加密方案。它正好公开了四个方法：

```java
// Source: frameworks/base/libs/securebox/src/com/android/security/SecureBox.java:142
public static KeyPair genKeyPair() throws NoSuchAlgorithmException;
public static byte[]  encrypt(@Nullable PublicKey theirPublicKey,
                              @Nullable byte[] sharedSecret,
                              @Nullable byte[] header,
                              @Nullable byte[] payload);
public static byte[]  decrypt(@Nullable PrivateKey ourPrivateKey,
                              @Nullable byte[] sharedSecret,
                              @Nullable byte[] header,
                              byte[] encryptedPayload);
public static byte[]  encodePublicKey(PublicKey publicKey);
public static PublicKey decodePublicKey(byte[] keyBytes);
```

这些签名体现了设计约定：

- 调用方可以使用接收方的**公钥**、**共享秘密**或**两者同时**进行加密（这种情况下，两者都需用于解密）。两者中至少有一个不能为 null。
- `header` 经过认证但未加密——它以明文传输，但 GCM 标签将其绑定到有效载荷，因此任何篡改都会导致解密失败并抛出 `AEADBadTagException`。
- `payload` 是加密的主体。两个输入都可以为 null 或空。

该库被构建为一个纯 `java_library`，没有 `static_libs`，也没有除 `@hide` 注解和 `ArrayUtils.concat` 辅助方法之外的 Android 依赖——这是有意选择的，以便相同的代码可以作为独立的加密单元进行审查。

#### SecureBox v2 线路格式

`encrypt(...)` 的输出是一个单一的字节数组，布局如下：

```
+--------+----------------+--------+----------------------------+
|        |                |        |                            |
| VERSION| sender pubKey  | nonce  |  AES-GCM(ciphertext || tag)|
| 2 B    | 65 B (DH only) | 12 B   |  variable                  |
|        |                |        |                            |
+--------+----------------+--------+----------------------------+
```

- **VERSION** 是常量 `0x02 0x00` ——小端序 2（即 SecureBox v2 中的 "v2"）。
- **sender pubKey** 仅在公钥路径（`theirPublicKey != null`）中存在。发送方为每次 `encrypt(...)` 调用生成一个临时的 P-256 密钥对，针对接收方的公钥执行 ECDH，并以非压缩点形式（`0x04 || X (32 B) || Y (32 B)`，`EC_PUBLIC_KEY_LEN_BYTES = 65`）输出自己的公钥。
- **nonce** 是每次调用的 12 字节新鲜随机数（`SecureRandom`）。
- **AES-GCM body** 是 AES-128-GCM 密文，后跟 16 字节认证标签（标准 JCE GCM 布局）。

HKDF 信息字符串根据模式不同而不同：

```java
// Source: frameworks/base/libs/securebox/src/com/android/security/SecureBox.java:77
private static final byte[] HKDF_INFO_WITH_PUBLIC_KEY =
        "P256 HKDF-SHA-256 AES-128-GCM".getBytes(StandardCharsets.UTF_8);
private static final byte[] HKDF_INFO_WITHOUT_PUBLIC_KEY =
        "SHARED HKDF-SHA-256 AES-128-GCM".getBytes(StandardCharsets.UTF_8);
```

混合两个信息字符串使得同一个库能够明确覆盖 ECDH 和纯共享秘密两种情况——派生的 AES 密钥绑定到其派生模式，因此即使密钥材料冲突，一种模式下加密的有效载荷也无法在另一种模式下解密。

完整的密钥派生链为：

1. `dhSecret = ECDH(senderPrivate, recipientPublic)`（在纯共享秘密模式下为空）
2. `keyingMaterial = dhSecret || sharedSecret`
3. `prk = HMAC-SHA-256(salt = "SECUREBOX" || 0x02 0x00, ikm = keyingMaterial)`
4. `K = first 16 bytes of HMAC-SHA-256(prk, info || 0x01)`（一个 HKDF 块）
5. 使用 `K`、`nonce`、AAD = `header` 进行 AES-128-GCM

这是一个教科书式的 HKDF 构造；唯一 Android 特有的是 `"SECUREBOX" || 0x02 0x00` 盐值和 API-37 稳定的信息字符串。

```mermaid
flowchart LR
    subgraph Encrypt["encrypt(theirPub, sharedSecret, header, payload)"]
        EphGen["genKeyPair → senderPriv, senderPub"]
        ECDH["dhSecret = ECDH(senderPriv, theirPub)"]
        Concat["keyingMaterial = dhSecret || sharedSecret"]
        HKDF["HKDF-SHA-256(salt='SECUREBOX'||0x02 0x00,<br/>info='P256 HKDF-SHA-256 AES-128-GCM',<br/>ikm=keyingMaterial) → K (16 B)"]
        Nonce["genRandomNonce → 12 B"]
        GCM["AES-128-GCM-Encrypt(K, nonce, aad=header, pt=payload)"]
        Out["VERSION (2) || senderPub (65) || nonce (12) || ciphertext"]
        EphGen --> ECDH --> Concat --> HKDF --> GCM --> Out
        Nonce --> GCM
    end
```

#### 解码时的曲线验证

`SecureBox` 自带其 P-256 参数（静态初始化器中的规范 NIST p、a、b、G、n 常量），而不是信任 JCE 来解析它们。原因是 `decodePublicKey(...)` 会验证接收到的点确实位于曲线上：

```java
// Source: frameworks/base/libs/securebox/src/com/android/security/SecureBox.java:430
private static void validateEcPoint(BigInteger x, BigInteger y) throws InvalidKeyException {
    if (x.compareTo(EC_PARAM_P) >= 0
            || y.compareTo(EC_PARAM_P) >= 0
            || x.signum() == -1
            || y.signum() == -1) {
        throw new InvalidKeyException("Point lies outside of the expected curve");
    }
    // Points on the curve satisfy y^2 = x^3 + ax + b (mod p)
    BigInteger lhs = y.modPow(BIG_INT_02, EC_PARAM_P);
    BigInteger rhs = x.modPow(BIG_INT_02, EC_PARAM_P)
            .add(EC_PARAM_A).mod(EC_PARAM_P)
            .multiply(x).add(EC_PARAM_B).mod(EC_PARAM_P);
    if (!lhs.equals(rhs)) {
        throw new InvalidKeyException("Point lies outside of the expected curve");
    }
}
```

这阻止了无效曲线攻击：控制 `encryptedPayload` 的攻击者无法偷偷传入位于较弱曲线上的恶意“公钥”，并利用由此产生的 ECDH 泄露来恢复接收方的私钥。此检查符合 IETF / NIST SP 800-56A 公钥验证指南，且在将密钥交给 `KeyAgreement` 之前执行。

编码形式也是有意选择的：非压缩 `0x04 || X || Y`，固定 65 字节，通过 `arraycopy` 小心处理二进制补码符号位的引导零（第 386-398 行）。固定宽度编码正是 `RecoverableKeyStoreManager` 稍后持久化为“保险库参数”blob 并交给恢复服务的格式。

#### 可恢复密钥库如何使用它

主要消费者是 LockSettings 可恢复密钥库的实现，位于 `frameworks/base/services/core/java/com/android/server/locksettings/recoverablekeystore/`：

| 文件 | SecureBox 的用途 |
|------|-------------------|
| `RecoverableKeyStoreManager.java` | 顶层服务，处理 `RecoveryController` AIDL；使用 SecureBox 将会话密钥端到端地包装到恢复代理的公钥。 |
| `KeySyncUtils.java` | 使用 SecureBox 以用户的 LSKF 派生共享秘密计算本地存储的加密快照（“应用密钥 + 每个用户的恢复密钥”）。 |
| `storage/RemoteLockscreenValidationSessionStorage.java` | 维护保护远程解锁会话的临时 SecureBox 密钥对（用于“查找我的设备”流程）。 |

高层次恢复流程：

1. 在**源**设备上，用户通过设置选择加入云端密钥库备份。系统从锁屏凭据（Gatekeeper 锚定）派生一个恢复密钥，然后使用 `SecureBox.encrypt(theirPublicKey = recoveryServicePublicKey, sharedSecret = recoverySalt, ...)` 为用户选择的恢复代理包装用户的应用密钥。
2. 包装后的 blob 通过恢复代理（例如 Google 的账户关联云服务）传输。云服务存储它但无法读取——只有拥有相应 `recoveryServicePrivateKey` 加上用户派生的 `sharedSecret` 的接收设备才能 `SecureBox.decrypt(...)` 它。
3. 在**目标**设备上，成功通过云发出的挑战重新输入锁屏凭据后，系统检索包装的 blob 并 `decrypt(...)` 它，用用户的可恢复密钥重新填充密钥库。

`header` 参数用于将每个 blob 绑定到其上下文（恢复代理 ID、保险库版本、预期槽位）。任何对该上下文的篡改都会使 GCM 标签无效并导致恢复失败——这正是恢复协议所需的属性。

#### 远程锁屏验证变体

`com.android.settings.password.RemoteLockscreenValidationFragment`（位于 `packages/apps/Settings/`）为不同的流程使用相同的 SecureBox 原语：在“查找我的设备”流程中进行**远程**解锁确认。Settings 通过 `SecureBox.genKeyPair()` 生成一个临时的 P-256 密钥对，将公钥发送给云服务，并使用私钥解密云的挑战响应。公钥路径（无共享秘密）的 `SecureBox.encrypt` 正是云服务在其端使用的。

这第二个消费者是 `SecureBox` 将 ECDH 仅模式作为一等 API 路径而不是坚持使用共享秘密的原因。

#### 为什么是一个单独的库而不是 JCE Provider

SecureBox 本可以作为一个 JCE `Cipher` Provider 发布，但它被刻意避免：

- 线路格式是单一固定形状，带有明确的版本字节——作为一个封闭的原语比作为可配置的算法更容易审计。
- 该库由 `system_server`（LockSettings）和应用程序（Settings）使用。将其打包为一个没有 Android 框架依赖的 `java_library`，意味着相同的编译类文件在两个上下文中都可以使用，没有 Provider 安装差异。
- 该实现必须在每个支持可恢复密钥库的 Android 设备上运行。避免使用 Provider 可以让代码在活动 JCE Provider 被替换或限制（例如，禁用通用 GCM 模式的 FIPS 模式构建）时仍然工作。

因此，`SecureBox` 是一个小巧、自包含、刻意保持简单的基础构建块——简单本身就是安全论证。自文件添加以来（2017 版权标头），v2 格式从未改变，消费者代码可以在整个支持可恢复密钥库的机群中依赖稳定的线路形状。

---
## 40.9 网络安全

### 40.9.1 网络安全配置

网络安全配置系统允许应用以声明式 XML 格式声明其网络安全偏好。其实现位于：

```
frameworks/base/packages/NetworkSecurityConfig/platform/src/android/security/net/config/
```

主类 `NetworkSecurityConfig.java` 管理：

```java
public final class NetworkSecurityConfig {
    public static final boolean DEFAULT_CLEARTEXT_TRAFFIC_PERMITTED = true;
    public static final boolean DEFAULT_HSTS_ENFORCED = false;

    private final boolean mCleartextTrafficPermitted;
    private final boolean mHstsEnforced;
    private final boolean mCertificateTransparencyVerificationRequired;
    private final PinSet mPins;
    private final List<CertificatesEntryRef> mCertificatesEntryRefs;
    private Set<TrustAnchor> mAnchors;
}
```

实现中的关键源文件：

| 文件 | 用途 |
|------|---------|
| `NetworkSecurityConfig.java` | 核心配置类 |
| `XmlConfigSource.java` | 解析来自 AndroidManifest 的 XML 配置 |
| `ManifestConfigSource.java` | 从清单文件读取配置引用 |
| `NetworkSecurityTrustManager.java` | 具有配置感知能力的 TLS 信任管理器 |
| `RootTrustManager.java` | 路由到每个域名配置的根信任管理器 |
| `Pin.java` / `PinSet.java` | 证书锁定支持 |
| `Domain.java` | 用于每个域名配置的域名匹配 |
| `SystemCertificateSource.java` | 系统 CA 证书提供方 |
| `UserCertificateSource.java` | 用户安装的 CA 证书提供方 |

### 40.9.2 XML 配置格式

应用在 `res/xml/network_security_config.xml` 中声明其网络安全策略：

```xml
<?xml version="1.0" encoding="utf-8"?>
<network-security-config>
    <!-- Base config applied to all connections -->
    <base-config cleartextTrafficPermitted="false">
        <trust-anchors>
            <certificates src="system" />
        </trust-anchors>
    </base-config>

    <!-- Per-domain overrides -->
    <domain-config>
        <domain includeSubdomains="true">api.example.com</domain>
        <pin-set expiration="2025-01-01">
            <pin digest="SHA-256">7HIpactkIAq2Y49orFOOQKurWxmmSFZhBCoQYcRhJ3Y=</pin>
            <!-- Backup pin -->
            <pin digest="SHA-256">fwza0LRMXouZHRC8Ei+4PyuldPDcf3UKgO/04cDM1oE=</pin>
        </pin-set>
        <trust-anchors>
            <certificates src="system" />
        </trust-anchors>
    </domain-config>

    <!-- Debug overrides (only in debuggable builds) -->
    <debug-overrides>
        <trust-anchors>
            <certificates src="user" />
        </trust-anchors>
    </debug-overrides>
</network-security-config>
```

### 40.9.3 明文流量限制

Android 逐步限制明文（非 TLS）HTTP 流量：

| targetSdkVersion | 默认明文 | 行为 |
|-----------------|-------------------|----------|
| <= 23 | 允许 | 无限制 |
| 24-27 | 允许 | 可通过配置选择退出 |
| >= 28 | **阻止** | 必须显式选择加入明文 |

当明文流量被阻止时，`HttpURLConnection` 和 OkHttp 拒绝建立 HTTP 连接，系统会记录一条警告。

### 40.9.4 证书锁定

证书锁定将域名绑定到特定公钥，即使 CA 被攻破，也能防止中间人攻击：

```mermaid
flowchart TD
    A[App connects to api.example.com] --> B[TLS handshake]
    B --> C[Server presents certificate chain]
    C --> D{Chain valid per system CAs?}
    D -->|No| E[Connection rejected]
    D -->|Yes| F{Pin-set configured?}
    F -->|No| G[Connection allowed]
    F -->|Yes| H{"Any cert in chain<br/>matches a pin?"}
    H -->|Yes| G
    H -->|No| I["Connection rejected<br/>Pin mismatch"]
```

锁定集具有强制性特性：

- **过期日期**——锁定会过期，这样错误的锁定不会永久性地导致应用连接中断。
- **备用锁定**——必须指定至少两个锁定（一个当前锁定，一个备用锁定），以便能够进行密钥轮换。

### 40.9.5 证书透明度

从 Android 16（Baklava）开始，针对新 SDK 级别的应用默认启用证书透明度验证：

```java
@ChangeId
@EnabledAfter(targetSdkVersion = Build.VERSION_CODES.BAKLAVA)
static final long DEFAULT_ENABLE_CERTIFICATE_TRANSPARENCY = 407952621L;
```

证书透明度确保证书由 CA 颁发后会被公开记录，从而使 CA 更难在未被发现的情况下颁发欺诈性证书。

### 40.9.6 信任锚配置

网络安全配置支持三种证书来源：

| 来源 | 描述 |
|--------|-------------|
| `system` | 系统 CA 存储库（`/system/etc/security/cacerts/`） |
| `user` | 用户安装的证书 |
| `@raw/my_ca` | 应用绑定的 CA 证书 |

对于针对 Android 7.0 及以上版本的应用，默认情况下**不**信任用户安装的 CA。这可以防止企业或家长控制代理静默拦截应用流量。

### 40.9.7 网络安全架构

```mermaid
graph TB
    subgraph "Application"
        App[App Code]
        NSC[network_security_config.xml]
    end

    subgraph "Framework"
        ASP[ApplicationConfig]
        ManifestSrc[ManifestConfigSource]
        XmlSrc[XmlConfigSource]
        RTM[RootTrustManager]
        NSTM[NetworkSecurityTrustManager]
    end

    subgraph "Platform"
        SysCA["System CA Store<br/>/system/etc/security/cacerts/"]
        UserCA["User CA Store<br/>/data/misc/user/0/cacerts-added/"]
        Conscrypt[Conscrypt TLS Provider]
    end

    App --> NSC
    NSC --> ManifestSrc
    ManifestSrc --> XmlSrc
    XmlSrc --> ASP
    ASP --> RTM
    RTM --> NSTM
    NSTM --> Conscrypt
    Conscrypt --> SysCA
    Conscrypt --> UserCA
```

### 40.9.8 XmlConfigSource 解析器

`XmlConfigSource.java` 解析应用的网络安全配置 XML。解析过程处理嵌套结构：

```xml
<network-security-config>
    <!-- Global defaults -->
    <base-config>
        <trust-anchors>
            <certificates src="system" />
        </trust-anchors>
    </base-config>

    <!-- Per-domain overrides (most specific wins) -->
    <domain-config>
        <domain includeSubdomains="true">example.com</domain>
        <trust-anchors>
            <certificates src="system" />
            <certificates src="@raw/custom_ca" />
        </trust-anchors>
    </domain-config>

    <!-- Nested domain configs for sub-paths -->
    <domain-config>
        <domain includeSubdomains="true">example.com</domain>
        <domain-config>
            <domain>api.example.com</domain>
            <pin-set>
                <pin digest="SHA-256">...</pin>
            </pin-set>
        </domain-config>
    </domain-config>
</network-security-config>
```

域名匹配遵循最具体匹配规则：`api.example.com` 将匹配具有锁定的嵌套配置，而 `www.example.com` 将匹配具有自定义 CA 的父配置。

### 40.9.9 证书透明度细节

证书透明度的工作方式是，要求 TLS 证书在接收之前必须记录到可公开审计的 CT 日志中。验证流程：

```mermaid
flowchart TD
    A[TLS Handshake] --> B[Server presents certificate]
    B --> C["Extract SCTs<br/>Signed Certificate Timestamps"]
    C --> D{SCTs present?}
    D -->|No| E{CT required?}
    E -->|Yes| F[Connection rejected]
    E -->|No| G[Continue without CT]
    D -->|Yes| H["Verify SCT signatures<br/>against known CT logs"]
    H --> I{Signatures valid?}
    I -->|No| F
    I -->|Yes| J{"Enough SCTs?<br/>Minimum depends on cert lifetime"}
    J -->|No| F
    J -->|Yes| K[Connection accepted]
```

SCT（签名证书时间戳）可以通过三种机制交付：

1. **TLS 扩展**——服务器在 TLS 握手过程中包含 SCT。
2. **OCSP 封套**——SCT 嵌入在 OCSP 响应中。
3. **X.509 扩展**——SCT 嵌入在证书本身中。

### 40.9.10 HTTPS 强制执行的演进

Android 逐步收紧了 HTTPS 要求：

| Android 版本 | 变更 |
|----------------|--------|
| 6.0 | 引入 `usesCleartextTraffic` 清单属性 |
| 7.0 | 引入网络安全配置；默认不信任用户 CA |
| 9.0 | 对于 targetSdk >= 28，`cleartextTrafficPermitted` 默认为 false |
| 10 | 默认启用 TLS 1.3 |
| 14 | 对于 targetSdk >= 34，仅信任系统 CA |
| 16 (Baklava) | 默认启用证书透明度 |
| 17 (Cinnamon Bun) | `usesCleartextTraffic` 清单属性已弃用；对于 targetSdk >= 37 忽略（见第35章 §35.8.10） |

### 40.9.11 DNS over TLS / DNS over HTTPS

Android 9+ 支持私有 DNS（DNS over TLS，端口 853）。Android 13+ 增加了 DNS over HTTPS（DoH）。这些功能可防止网络观察者以明文形式看到 DNS 查询。其实现位于可更新的 Mainline 模块 `DnsResolver` 中，与应用级别的网络安全配置分开。

私有 DNS 模式：

| 模式 | 行为 |
|------|----------|
| **关闭** | 标准 DNS（明文 UDP 端口 53） |
| **自动** | 尝试 DoT，回退到标准 DNS |
| **私有 DNS 提供商** | 始终使用 DoT 连接到指定主机名，如果不可用则失败 |

自动模式发现的工作方式：

1. 尝试对网络提供的 DNS 服务器进行端口 853 上的 TLS 连接。
2. 如果服务器支持 DoT 且其证书有效，则使用 DoT。
3. 如果不支持，则回退到标准 DNS。

### 40.9.12 VPN 安全集成

Android 的 VPN 框架与安全模型集成：

- VPN 应用接收 `BIND_VPN_SERVICE` 权限。
- VPN 流量通过 TUN 接口路由。
- VPN 应用可以看到所有 DNS 查询和网络流量，但是：
  - 它在 `untrusted_app` SELinux 域中运行。
  - 它无法访问其他应用的文件或进程。
  - 它无法将权限提升到网络观察之外。
- 始终开启的 VPN 可以配置为在 VPN 断开连接时阻止所有流量。

### 40.9.13 系统服务的网络安全

系统服务具有不同的网络安全属性：

```te
# From private/app.te - apps cannot access certain network interfaces
neverallow all_untrusted_apps domain:netlink_kobject_uevent_socket *;
neverallow all_untrusted_apps domain:netlink_socket *;

# Restricted socket ioctls
neverallowxperm all_untrusted_apps domain:{
    icmp_socket rawip_socket tcp_socket udp_socket
} ioctl priv_sock_ioctls;
```

这确保即使某个应用攻破了网络栈，它也无法使用特权网络操作，例如原始套接字、ICMP 操作或 netlink 配置。
## 40.10  Android 17 安全更新

Android 17 同时从三个方面推进了硬件支持的安全栈：它为 KeyMint 添加了首个后量子密钥算法，将安全时钟接口整合到 KeyMint 可信应用中，并让整个 KeyMint/Gatekeeper 信任域能够运行在通过 `IAccessor` 访问的保护虚拟机中。Keystore2 还增加了一个可选的认证证书后处理钩子和一组远程密钥预配安全限制。本节将这些变更整合到上述架构中。

（Android 17 引入的、与安全无关的进程内原生沙箱将在其关于轻量级故障隔离沙箱的章节中介绍；本章仅说明 KeyMint 和 Gatekeeper 不受其影响。）

### 40.10.1  ML-DSA 后量子密钥

最重要的密码学变化是 ML-DSA（模格数字签名算法，FIPS 204），即 CRYSTALS-Dilithium 的标准化形式。这是通过 KeyMint HAL 公开的第一个后量子签名方案。HAL 将其作为新的顶级算法添加到 `hardware/interfaces/security/keymint/aidl/android/hardware/security/keymint/Algorithm.aidl` 中：

```aidl
enum Algorithm {
    RSA = 1,
    // 2 removed, do not reuse.
    EC = 3,
    ML_DSA = 4,
    AES = 32,
    TRIPLE_DES = 33,
    HMAC = 128,
}
```

支持两个参数集，由 `MlDsaVariant.aidl` 选择：

```aidl
enum MlDsaVariant {
    // ML-DSA-44 is not supported.
    ML_DSA_65 = 1,
    ML_DSA_87 = 2,
}
```

由于 ML-DSA 参数集不像 RSA 和 EC 那样由单个密钥大小整数描述，因此变体通过新标签而不是 `Tag::KEY_SIZE` 来传递。`Tag.aidl` 定义了 `ML_DSA_VARIANT = TagType.ENUM | 11`，而 `KeyParameterValue.aidl` 添加了相应的 `MlDsaVariant mlDsaVariant` 分支。`hardware/interfaces/security/keymint/aidl/android/hardware/security/keymint/IKeyMintDevice.aidl` 中的约定明确了规则：必须提供 `Tag::ML_DSA_VARIANT` 才能生成 ML-DSA 密钥（否则 `generateKey` 返回 `ErrorCode::UNSUPPORTED_ML_DSA_VARIANT`，在 `ErrorCode.aidl` 中定义为 `-87`）；不传递 `KEY_SIZE`；TEE 实现必须同时支持 ML-DSA-65 和 ML-DSA-87；StrongBox 完全不支持 ML-DSA；允许的唯一用途是 `SIGN` 或 `ATTEST_KEY`（不能同时使用）；唯一的摘要算法是 `Digest::NONE`。

该变体也会记录在认证记录中。`KeyCreationResult.aidl` 中记录的 `AuthorizationList` 模式将其作为 `mlDsaVariant [11] EXPLICIT INTEGER OPTIONAL` 携带，这是新标签的 ASN.1 对应项。

参考 KeyMint TA 在 `system/keymint/common/src/crypto/mldsa.rs` 中实现了该算法。公钥编码为 `SubjectPublicKeyInfo`，其 `AlgorithmIdentifier` OID 对于 ML-DSA-65 是 `2.16.840.1.101.3.4.3.18`，对于 ML-DSA-87 是 `2.16.840.1.101.3.4.3.19`（RFC 9881），参数为空。

Android 17 之后的 KeyMint 算法分类如下。

```mermaid
flowchart TD
    A["Algorithm.aidl"] --> B["Asymmetric"]
    A --> C["Symmetric block"]
    A --> D["MAC"]
    B --> B1["RSA = 1"]
    B --> B2["EC = 3"]
    B --> B3["ML_DSA = 4 (post-quantum, Android 17)"]
    C --> C1["AES = 32"]
    C --> C2["TRIPLE_DES = 33"]
    D --> D1["HMAC = 128"]
    B3 --> E["MlDsaVariant.aidl"]
    E --> E1["ML_DSA_65 = 1"]
    E --> E2["ML_DSA_87 = 2"]
```

### 40.10.2  ML-DSA 种子导入

ML-DSA 私钥完全由 32 字节的种子决定；扩展后的大密钥（ML-DSA-65 为 4032 字节，ML-DSA-87 为 4896 字节）由种子派生而来。因此，Android 17 允许以种子形式而非扩展 blob 导入密钥。`system/keymint/common/src/crypto/mldsa.rs` 定义了 `SEED_SIZE = 32` 并将密钥存储为种子本身：

```rust
pub enum Key {
    MlDsa65([u8; SEED_SIZE]),
    MlDsa87([u8; SEED_SIZE]),
}
```

`import_raw_key` 接受一个原始的 32 字节种子加上一个变体，而 `import_pkcs8_key` 接受 RFC 9881 第 6 节中定义的 PKCS#8 格式。该 PKCS#8 结构包含 `CHOICE`，可选种子/扩展密钥/两者；实现仅支持种子选项。由于种子长度固定为 32 字节，代码跳过了完整的 ASN.1 解析，而是匹配一个 22 字节的 DER 前缀（SEQUENCE、版本、算法 OID 以及上下文标记的种子包装器），后跟种子字节。任何其他长度或前缀都将被拒绝并返回 `InvalidArgument`。Keystore2 在服务端镜像了这一行为：不安全（软件）导入 ML-DSA 私钥期望使用 PKCS#8 种子格式。

### 40.10.3  时间戳接口整合到 KeyMint HAL

由 `hardware/interfaces/security/secureclock/aidl/` 中的 `ISecureClock` 定义的认证时间戳，用于限定 `HardwareAuthToken` 的新鲜度。在 Android 17 中，安全时钟功能由 KeyMint 可信应用本身提供，而不是由单独的时间戳服务提供。位于 `system/keymint/ta/src/lib.rs` 的 KeyMint TA 分发循环直接处理 `SecureClockGenerateTimeStamp` 请求，调用 `system/keymint/ta/src/clock.rs` 中的 `generate_timestamp`：

```rust
pub fn generate_timestamp(&self, challenge: i64) -> Result<TimeStampToken, Error> {
    if let Some(clock) = &self.imp.clock {
        let mut ret =
            TimeStampToken { challenge, timestamp: clock.now().into(), mac: Vec::new() };
        let mac_input = self.dev.keys.timestamp_token_mac_input(&ret)?;
        ret.mac = self.device_hmac(&mac_input)?;
        Ok(ret)
    } else {
        Err(km_err!(Unimplemented, "no clock available"))
    }
}
```

由于 KeyMint 和安全时钟现在共享同一个 `device_hmac` 共享秘密，单个可信应用即可签发和验证时间戳令牌，从而消除了对独立 `hal_timestamp_service` 的需求。SELinux 策略也相应更新：`system/sepolicy/private/hal_keymint.te` 不再附加单独的时间戳服务属性，文档化的模型是“keymint HAL 同时提供时间戳接口”。

这一变化也解释了第 40.4.12 节中提到的弃用。`IKeyMintDevice.aidl` 中的 `deviceLocked` 方法仍接受 `TimeStampToken` 参数，但标记为 `@deprecated`，且其参数注释为“因弃用而不适用”，因此符合规范的实现返回 `ErrorCode::UNIMPLEMENTED` 并且从不使用该令牌。

### 40.10.4  保护虚拟机内的 KeyMint、Gatekeeper 和 RKP

Android 17 将保护虚拟机（Microdroid）模型扩展到硬件支持的安全 HAL。KeyMint、Gatekeeper、SecureClock、SharedSecret 和远程预配组件接口可以托管在安全虚拟机内，并通过 `android.os.IAccessor` 代理访问，而不是直接在 `servicemanager` 中注册厂商服务。`servicemanager` 将客户端可见的名称解析为 `IAccessor`，后者将 binder 流量转发到虚拟机中。

`system/sepolicy/private/service.te` 为每个访问器定义了专用的 SELinux 类型，以便策略可以将虚拟机内服务与主机注册的服务区分开来：

```
type accessor_trusty_keymint_comm_service, service_manager_type;
type accessor_trusty_gatekeeper_service, service_manager_type;
type accessor_trusty_hwcrypto_sharedsecret_service, service_manager_type;
type accessor_trusty_keymint_provisioning_service, service_manager_type;
type accessor_trusty_keymint_provisioning_thal_service, service_manager_type;
type accessor_trusty_keymint_remotelyprovisionedcomponent_service, service_manager_type;
type accessor_trusty_keymint_secureclock_service, service_manager_type;
```

`system/sepolicy/private/service_contexts` 将 `IAccessor` 命名空间下的名称绑定到这些类型，例如：

```
android.os.IAccessor/ICommService/security_vm_keymint              u:object_r:accessor_trusty_keymint_comm_service:s0
android.os.IAccessor/IGatekeeper/security_vm_gatekeeper            u:object_r:accessor_trusty_gatekeeper_service:s0
android.os.IAccessor/IRemotelyProvisionedComponent/security_vm_keymint u:object_r:accessor_trusty_keymint_remotelyprovisionedcomponent_service:s0
android.os.IAccessor/ISecureClock/security_vm_keymint             u:object_r:accessor_trusty_keymint_secureclock_service:s0
android.os.IAccessor/IProvisioning/security_vm_keymint            u:object_r:accessor_trusty_keymint_provisioning_thal_service:s0
```

系统端的 KeyMint HAL 在 `system/sepolicy/private/hal_keymint_system.te` 中被授予对其访问器的 `find` 权限，并且在 keymint-in-vm 策略中增加了按接口的访问器权限（“keymint-in-vm: Add permissions for IRemotelyProvisionedComponent accessor”，以及 `ISecureClock`、`IProvisioning`、`ISharedSecret` 和 `IGatekeeper` 的等价项）。结果是，整个信任根 HAL 面可以隔离在保护虚拟机内，而框架通过普通的 binder 名称继续与其通信。

实现这一点的访问器间接机制如下所示。

```mermaid
flowchart LR
    KS["Keystore2 / system_server"] --> SM["servicemanager"]
    SM --> ACC["IAccessor proxy<br/>(accessor_trusty_keymint_*)"]
    ACC --> VM["Security VM (Microdroid)"]
    VM --> KM["KeyMint TA"]
    VM --> RKP["IRemotelyProvisionedComponent"]
    VM --> SC["ISecureClock"]
    VM --> GK["IGatekeeper"]
```

### 40.10.5  远程密钥预配加固

Android 17 中的几项 RKP 更改收紧了 Keystore2 何时以及如何访问预配守护进程（RKPD）：

- **RKP 依赖于主机名属性。** `system/security/keystore2/src/remote_provisioning.rs` 中的 `RemProvState::is_rkp_enabled` 现在仅在 `remote_provisioning.hostname` 设置为非空值时将 RKP 视为启用。在未配置主机名的纯 RKP 设备上，密钥生成将失败并返回 `ResponseCode::OUT_OF_KEYS_PERMANENT_ERROR`，而不是静默回退，从而尽早暴露配置错误，而不是分发未经认证的密钥。

- **ML-DSA 被视为 RKP 的非对称算法。** `is_asymmetric_key` 匹配 `Algorithm::RSA`、`Algorithm::EC`，现在还包括 `Algorithm::ML_DSA`，因此后量子密钥通过与传统非对称密钥相同的远程认证路径流动。

- **并发 RKPD 调用数量受限。** `system/security/keystore2/rkpd_client/src/lib.rs` 定义了 `RKP_MAX_CONCURRENT_OPERATIONS = 15`，并使用 `ConcurrentOperation` RAII 计数器保护每次调用；超出上限将返回 `TooManyConcurrentOperations`，而不是使系统其余线程因网络往返而饥饿。

```mermaid
flowchart TD
    A["generateKey (asymmetric, app domain)"] --> B{"is_rkp_enabled()<br/>hostname set?"}
    B -->|No, RKP-only| C["OUT_OF_KEYS_PERMANENT_ERROR"]
    B -->|No, hybrid| D["Fall back to factory key"]
    B -->|Yes| E{"under concurrency cap?"}
    E -->|No| F["TooManyConcurrentOperations"]
    E -->|Yes| G["Fetch key + cert chain from RKPD"]
```

### 40.10.6  认证证书后处理

Keystore2 获得了一个可选的钩子，可以在 KeyMint 生成 RKP 认证证书链后重写该链。当系统属性 `remote_provisioning.use_cert_processor` 为 true 时，`system/security/keystore2/src/security_level.rs` 中的 `KeystoreSecurityLevel::generate_key` 会将新生成的链通过 `process_certificate_chain`（位于 `system/security/keystore2/postprocessor_client/src/lib.rs`）路由，而不是存储原始链。该辅助函数连接到延迟启动的 binder 服务 `rkp_cert_processor.service`，超时时间为 5 秒；如果连接超时，则通过 `AtomicBool` 锁存故障，以便在下一次重启之前不再重试后处理器。关键是，任何故障都会回退到原始证书链，因此后处理永远不会阻塞密钥生成。

后处理器服务本身位于 `packages/services/DroidfoodAttestationFixer` 中。它构建了一个 Rust 二进制文件 `rkp_cert_processor`，该文件注册了一个实现 `IKeystoreCertificatePostProcessor`（定义在 `system/security/keystore2/aidl/android/security/postprocessor/` 中）的延迟 AIDL 服务。其 `processKeystoreCertificates` 实现位于 `packages/services/DroidfoodAttestationFixer/src/lib.rs` 中，将叶子证书和剩余链进行 base64 编码，通过一个小型 `libcurl` 桥接器发送到后端，并返回重写后的链（任何解码或服务器错误时回退到原始链）。整个软件包由标志控制：其 `droidfood_attestation_flags.aconfig` 声明了 `droidfood_attestation_bringup`（`android.security.postprocessor` 包中的一个 `is_fixed_read_only` 标志），并且该服务安装到 `system_ext`，从 `packages/services/DroidfoodAttestationFixer/droidfoodattestation.rc` 启动为 `disabled` / `oneshot`，因此仅在为 Droidfood（内部 dogfood）程序显式启用时运行。

后处理流程（包括其故障安全回退）如下所示。

```mermaid
flowchart TD
    A["generate_key produces RKP chain"] --> B{"use_cert_processor property?"}
    B -->|No| C["Store raw concatenated chain"]
    B -->|Yes| D["process_certificate_chain"]
    D --> E{"connect to rkp_cert_processor.service<br/>within 5s?"}
    E -->|No| F["Latch failure, use original chain"]
    E -->|Yes| G["processKeystoreCertificates over libcurl"]
    G --> H{"server returned valid chain?"}
    H -->|No| F
    H -->|Yes| I["Replace leaf + remaining chain"]
```

### 40.10.7  通过 JCA 的 HPKE 混合公钥加密

混合公钥加密（HPKE，RFC 9180）将 KEM（密钥封装）、KDF 和 AEAD 组合为一个方案：发送方将新的对称密钥封装到接收方的公钥上，并使用该密钥密封消息，因此接收方只需要其私钥即可打开。BoringSSL 已经实现了 HPKE 一段时间，Conscrypt 内部也暴露了它，但 Android 17 将其提升为 `android.crypto.hpke` 下的公共 API，由 `com.android.libcore.hpke_public_api` aconfig 标志（`libcore/libcore.aconfig`）控制。

公共接口位于 libcore 中的 `libcore/luni/src/main/java/android/crypto/hpke/`。应用不与 JCA `Cipher` 通信；而是以 `Hpke` 为入口点，该入口点通过 JCA 提供者机制，在自定义服务类型 `ConscryptHpke` 下解析实现：

```java
// app code
Hpke hpke = Hpke.getInstance(
        "DHKEM_X25519_HKDF_SHA256/HKDF_SHA256/AES_128_GCM");
Sender sender = new Sender.Builder(hpke, recipientPublicKey).build();
byte[] enc = sender.getEncapsulated();   // send to recipient
byte[] ct  = sender.seal(plaintext, aad);
```

套件名称是一个 `KEM/KDF/AEAD` 三元组。三个组件使用 `AlgorithmParameterSpec` 子类命名，每个子类都是 `java.security.spec.NamedParameterSpec`：`KemParameterSpec`（例如 `DHKEM_X25519_HKDF_SHA256`）、`KdfParameterSpec`（`HKDF_SHA256`）和 `AeadParameterSpec`，其常量为 `AeadParameterSpec.AES_128_GCM`、`AES_256_GCM` 和 `CHACHA20POLY1305`。

面向提供者的契约是 `HpkeSpi`（`libcore/luni/src/main/java/android/crypto/hpke/HpkeSpi.java`），即密码学提供者实现以提供 HPKE 的服务提供者接口。其方法镜像了 RFC 操作：

```java
void engineInitSender(PublicKey recipientKey, byte[] info,
        PrivateKey senderKey, byte[] psk, byte[] psk_id);
void engineInitRecipient(byte[] encapsulated, PrivateKey recipientKey,
        byte[] info, PublicKey senderKey, byte[] psk, byte[] psk_id);
byte[] engineSeal(byte[] plaintext, byte[] aad);
byte[] engineOpen(byte[] ciphertext, byte[] aad);
byte[] engineExport(int length, byte[] context);
byte[] getEncapsulated();
```

Conscrypt 在其提供者中注册了这些实现。`OpenSSLProvider`（`external/conscrypt/repackaged/common/src/main/java/com/android/org/conscrypt/OpenSSLProvider.java`）为每个受支持的 KEM/KDF/AEAD 三元组添加一个 `ConscryptHpke.<suite>` 条目，选择适配器类，当平台上存在公共接口 `android.crypto.hpke.HpkeSpi` 时，该适配器类桥接到该接口：

```java
String baseClass = classExists("android.crypto.hpke.HpkeSpi")
        ? PREFIX + "AndroidHpkeSpi" : PREFIX + "HpkeImpl";
put("ConscryptHpke.DHKEM_X25519_HKDF_SHA256/HKDF_SHA256/AES_128_GCM",
        baseClass + "$X25519_AES_128");
```

`AndroidHpkeSpi`（`external/conscrypt/repackaged/platform/src/main/java/com/android/org/conscrypt/AndroidHpkeSpi.java`）将公共 `HpkeSpi` 适配到 Conscrypt 的内部 SPI，而 `HpkeImpl`（`.../common/src/main/java/com/android/org/conscrypt/HpkeImpl.java`）通过 `NativeCrypto.EVP_HPKE_CTX_*` 驱动 BoringSSL。因此，流程为：`Hpke.getInstance()` -> `Provider.getService("ConscryptHpke", suite)` -> `AndroidHpkeSpi` -> `HpkeImpl` -> BoringSSL。当前实现支持基础 HPKE 模式；PSK 和认证模式尚未接入。

### 40.10.8  锁屏速率限制重命名和恢复短链接

`frameworks/base` 中有两个较小的锁屏变化。首先，报告主认证被限制多长时间的方法被重命名：`LockPatternUtils#getLockoutAttemptDeadline(int)` 变为 `getLockoutEndTime(int)`，现在返回 `java.time.Duration` 而不是原始截止时间戳。该值是自启动以来用户可以再次尝试 PIN、图案或密码的时间，如果没有锁定限制则返回 `Duration.ZERO`（`frameworks/base/core/java/com/android/internal/widget/LockPatternUtils.java`，第 1187-1197 行）。结果通过 `PropertyInvalidatedCache` 提供，并由锁设置 binder 接口（`ILockSettings.aidl`，第 76 行）上的 `ParcelDuration getLockoutEndTime(int userId)` 支持。

其次，新的字符串资源 `config_lockscreenLockoutShortlink`（默认 `g.co/android/unlock`）为锁屏界面提供了一个恢复 URL，在设备被锁定时显示（`frameworks/base/core/res/res/values/config.xml`，第 1552 行，其 `java-symbol` 在 `symbols.xml` 中）。当设置了 `android.security.Flags.lockscreenTimeoutShortlink` aconfig 标志时，SystemUI 会将其代入锁定界面的消息中（`frameworks/base/packages/SystemUI/src/com/android/systemui/bouncer/shared/model/BouncerMessageStrings.kt`），因此忘记凭据的用户会被引导至帐户恢复流程，而不是仅仅被告知等待。

### 40.10.9  SELinux memfd 类兼容性

Android 17 期望 SELinux 策略将匿名内存文件描述符视为其自己的对象类。内核和 `libsepol` 带有一个策略能力 `memfd_class`（`external/selinux/libsepol/src/polcaps.c` 中的 `POLICYDB_CAP_MEMFD_CLASS`）；启用后，内核将 `memfd_create()` 描述符标记为 `memfd_file` 类，而不是将其归入通用 `file` 类。AOSP 的用户空间策略已经定义了该类（`system/sepolicy/private/security_classes` 中的 `class memfd_file`），并遍布使用：`domain.te` 授予每个域对其自身描述符的 `memfd_file` 访问权限，并锁定其他域的 `ioctl`，媒体、传感器、分配器和 zygote 域通过 IPC 传递 `memfd_file` 描述符（`system/sepolicy/private/domain.te`、`app.te`、`mediaserver.te`）。

由于这些允许规则显式命名了 `memfd_file` 类，因此如果设备的内核未启用 `memfd_class` 能力，这些描述符将被标记为 `file`，`memfd_file` 规则将永远无法匹配，受影响的 IPC 将被拒绝。因此，设备必须启用 `memfd_class` 策略能力并支持 `memfd_file` 类，以便发布的策略按原样生效。

### 40.10.10  按应用 Keystore 密钥限制（API 37）

Android 17 限制了单个应用（UID）可能持有的 Keystore 密钥数量，以防止失控或滥用密钥创建导致 keystore 数据库膨胀。`keystore2` 为每个应用强制执行一个回退上限，并为针对 API 37 的应用设置更严格的上限：

```rust
// system/security/keystore2/src/security_level.rs
/// The fallback limit on the number of keys per app. All apps must stay within this limit.
const DEFAULT_PER_UID_KEY_LIMIT: i32 = 200_000;   // line 79
const API_37_PER_UID_KEY_LIMIT: i32 = 50_000;     // line 82
```

该检查由 `keystore2` 的 aconfig 标志 `limit_keys_per_uid` 控制（`security_level.rs:563`）：启用后，针对 Android 17 的应用密钥生成在其密钥数达到 `API_37_PER_UID_KEY_LIMIT` 时失败（第 584 行的比较），对调用者显示为 Keystore 错误；低于目标版本的应用保持较宽松的 200,000 回退限制。`keystore2` 还跟踪每个 UID 的密钥计数以用于诊断——`dumpsys` 通过 `KEYS_PER_UID_MAX_UIDS` / `KEYS_PER_UID_MIN_KEY_COUNT`（`system/security/keystore2/src/maintenance.rs:436`-440）打印最严重的违规者——因此 OEM 可以在强制执行生效之前发现接近上限的应用。
## 40.11  安全态势与版本演进

本节从单个子系统退后一步，审视 Android 如何保持其安全性的时效性：可更新组件、补丁级别，以及最终演变为上述 Android 17 特性的长期攻击面缩减历程。

### 40.11.1  安全更新与 Mainline 模块

从 Android 10 开始，安全关键组件可以通过 Project Mainline 独立于完整系统更新进行更新：

| 模块 | 安全角色 |
|--------|-------------|
| **Conscrypt** | TLS 实现（证书验证、密码套件） |
| **DNS 解析器（DNS Resolver）** | 私有 DNS（DoT/DoH） |
| **媒体编解码器（Media Codecs）** | 防止基于媒体的利用 |
| **网络（Networking）** | 网络栈安全补丁 |
| **权限控制器（Permission Controller）** | 权限管理与隐私 |
| **DocumentsUI** | 防止文件管理器利用 |
| **网络共享（tethering）** | 热点/网络共享安全 |

这些模块通过 Play 商店以 APEX 软件包形式更新，使 Google 能够推送安全修复而无需等待 OEM/运营商批准。

### 40.11.2  月度安全补丁级别

Android 使用两个安全补丁级别：

1. **平台 SPL**（`ro.build.version.security_patch`）：对 Android 框架、系统库和核心的补丁。
2. **供应商 SPL**（`ro.vendor.build.security_patch`）：对供应商组件、硬件抽象层（HAL）和内核的补丁。

两者均为日期形式（例如 `2026-03-05`）。CTS 验证设备的补丁级别与其声称的安全补丁是否匹配。

密钥库（Keystore）认证证书包含补丁级别，使依赖方能够要求设备达到最低补丁级别后才可信任。

### 40.11.3  攻击面随时间的缩减

每个 Android 版本都减少了攻击面：

| 版本 | 关键安全改进 |
|---------|-------------------------|
| 5.0 | SELinux 强制访问控制、全盘加密（FDE） |
| 6.0 | 运行时权限、已验证启动 v1（Verified Boot v1） |
| 7.0 | 基于文件的加密（FBE）、网络安全配置、已验证启动 v2（AVB） |
| 8.0 | Treble HAL 隔离、所有应用使用 seccomp |
| 9.0 | StrongBox、生物识别提示（BiometricPrompt）、默认关闭明文 |
| 10 | 作用域存储（Scoped storage）、强制 FBE、每个应用挂载命名空间 |
| 11 | 强制作用域存储、一次性权限 |
| 12 | KeyMint AIDL、远程密钥配置（Remote Key Provisioning） |
| 13 | SDK 沙箱、照片选择器 |
| 14 | 凭据管理器（Credential Manager）、改进的通行密钥支持 |
| 15 | 每应用语言区域、更严格的意图（Intent）限制 |
| 16 | 高级保护模式、身份凭证成熟度提升 |
| 17 | ML-DSA 后量子密钥、受保护虚拟机中的 KeyMint/Gatekeeper、RKP 强化 |

### 40.11.4  安全架构原则

从代码中涌现出若干横切原则：

1. **无单点故障**——每个安全机制的设计目标是在其他机制被绕过时依然有用。即使 DAC 权限错误，SELinux 也能阻止访问；即使文件系统权限被绕过，加密也能保护数据；即使攻击者拥有 root 权限，已验证启动也能检测篡改。

2. **硬件锚定的信任**——最敏感的操作（密钥存储、认证验证、启动验证）锚定在软件无法修改的硬件中。TEE、StrongBox 和启动 ROM 熔丝提供了软件入侵无法违背的保证。

3. **最小权限原则**——每个组件以所需的最低权限运行。应用开始时没有任何权限。HAL 被限定在其特定领域内。甚至系统服务也受到 SELinux 的 neverallow 规则限制。

4. **独立层的纵深防御**——沙箱由 UID 隔离 *和* SELinux *和* seccomp *和* 挂载命名空间共同强制执行。攻击者必须同时绕过所有这些机制。

5. **渐进式收紧**——每个 Android 版本都针对目标新 SDK 级别的应用收紧限制，同时保持对旧应用的向后兼容。这在版本化的 untrusted_app 域和网络安全配置默认值中可见。

6. **开源验证**——所有安全关键代码（SELinux 策略、AVB、Keystore2、生物识别 HAL）均为开源，允许独立审计和验证。

### 40.11.5  AOSP 中的安全测试

AOSP 包含广泛的安全测试：

| 测试套件 | 路径 | 测试内容 |
|-----------|------|-------|
| SELinux CTS | `system/sepolicy/tests/` | Neverallow 验证、上下文正确性 |
| Keystore VTS | `hardware/interfaces/security/keymint/aidl/vts/` | HAL 一致性 |
| ML-DSA VTS | `hardware/interfaces/security/keymint/aidl/vts/functional/MlDsaTest.cpp` | 后量子密钥一致性 |
| 生物识别 VTS | `hardware/interfaces/biometrics/fingerprint/aidl/vts/` | HAL 一致性 |
| AVB 测试 | `external/avb/test/` | 镜像验证、签名 |
| Keystore2 单元测试 | `system/security/keystore2/src/*/tests.rs` | Rust 单元测试 |
| Treble sepolicy 测试 | `system/sepolicy/treble_sepolicy_tests_for_release/` | 供应商隔离 |

运行 SELinux 测试：

```bash
# Build the sepolicy tests
mmm system/sepolicy/tests

# Run treble sepolicy tests
python3 system/sepolicy/tests/treble_tests.py \
    -l system/sepolicy/prebuilts/api/<api>/ \
    -f <compiled_policy>
```

运行 Keystore2 测试：

```bash
# Rust unit tests
cd system/security/keystore2
atest keystore2_test
```

如需更深入的背景信息，请参阅 Android 安全公告（追踪月度补丁和 CVE）、Android CDD（列出强制性安全要求），以及源码树内的 README 文件（`external/avb/README.md`、`system/sepolicy/README.md` 和 `system/security/keystore2/` 下的 Keystore2 设计说明），每个子系统均有详细文档。

---
## 40.12 AuthGraph：安全组件间的认证密钥交换

上述多个子系统在不共享 Binder 传输层的两个安全域之间建立了加密且双向认证的通道——例如，运行在受保护虚拟机（protected VM）中的客户端与 TEE 中的 SecretKeeper 服务之间的通信。引导该通道的协议是 AuthGraph，一种带有 AIDL 契约 `IAuthGraphKeyExchange`（`hardware/interfaces/security/authgraph/aidl/android/hardware/security/authgraph/IAuthGraphKeyExchange.aidl`）的认证密钥交换（AKE）协议，其 Rust 参考实现约 7.5K 行，位于 `system/authgraph/` 下。

### 40.12.1 AuthGraph 提供的功能

AuthGraph 在名为 P1（*源端*，通常是客户端）和 P2（*宿端*，通常是服务）的两方之间协商一对对称会话密钥——每个方向一个密钥。每一方必须已持有两样东西（在 AIDL 头部中描述）：一个**持久身份**（签名密钥，其公钥包含在自签名或 DICE 证书链中）和一个**每启动密钥**（内存中的对称密钥，生命周期为一次启动）。输出是两个 256 位 AES 密钥加上一个共享的 `session_id`，此后双方即可交换加密且具有抗重放能力的消息。

整个协议中有两个反复出现的设计选择。首先，派生密钥从不以明文形式返回：它们被包裹在 *arcs*（圆弧）中——这些是经过持有方每启动密钥加密的 CBOR/COSE 数据块，其受保护头部记录了对端身份、会话 ID 以及认证是否已完成。Arc 一方面向普通世界隐藏密钥，另一方面让通信方在调用之间几乎保持无状态。其次，双向认证与密钥材料绑定：每一方使用其持久签名密钥对 `session_id`（基于两个 nonce 的 HMAC）进行签名，对端则使用对端身份中的证书链验证该签名，因此无法生成有效签名的中间人将被拒绝。

### 40.12.2 四方法握手

接口定义了四个方法。其中三个在握手过程中运行——P1 上的 `create` 和 `finish`，P2 上的 `init`——而 `authenticationComplete` 允许 P2 在看到 P1 的签名后带外完成握手。共享秘密本身是基于 NIST P-256 曲线的临时 ECDH 协议：每一方生成一个新鲜的 P-256 密钥对和一个 16 字节的 nonce，Diffie-Hellman 结果 `Z` 经过 HKDF 派生得到会话密钥。

```mermaid
sequenceDiagram
    participant P1 as "P1 source (client)"
    participant P2 as "P2 sink (service)"
    P1->>P1: "create(): ephemeral P-256 key + nonce"
    P1->>P2: "init(peerPubKey, peerId, peerNonce, peerVersion)"
    Note over P2: "ECDH -> Z, HKDF -> 2 session keys + MAC key,<br/>compute session_id, sign it"
    P2-->>P1: "KeInitResult (P2 pubkey, nonce, shared-key arcs, session_id, signature)"
    P1->>P1: "finish(): ECDH -> Z, derive keys, verify P2 signature, sign session_id"
    P1-->>P2: "authenticationComplete(P1 signature, sharedKeys)"
    Note over P2: "verify P1 signature, mark arcs authentication_complete = true"
```

流程按照 AIDL 文档逐步进行：

1. **`create()`** 在 P1 上运行。它生成一个 `SessionInitiationInfo`：包含临时 P-256 公钥（对应的私钥以 arc 形式密封在 P1 的每启动密钥下）、16 字节 nonce、P1 的持久身份以及 P1 支持的最高协议（AIDL）版本。
2. **`init(peerPubKey, peerId, peerNonce, peerVersion)`** 在 P2 上运行。P2 生成自己的临时 P-256 密钥对和 nonce，计算 ECDH 秘密 `Z`，并使用 CBOR 格式的 `salt_input`（绑定了两个版本、两个公钥、两个 nonce 以及两个证书链）的 SHA-256 摘要作为 HKDF 的盐值来派生加密秘密。由此派生两个 AES-256 密钥——上下文分别为 `b"KE_ENCRYPTION_KEY_SOURCE_TO_SINK"` 和 `b"KE_ENCRYPTION_KEY_SINK_TO_SOURCE"`——以及一个 HMAC 密钥（`b"KE_HMAC_KEY"`）。它使用 HMAC 对两个 nonce 生成 `session_id`，并用其身份密钥对其进行签名，最后将所有内容作为 `KeInitResult` 返回，其中两个会话密钥以 arc 形式返回，标记为 `authentication_complete = false`。
3. **`finish(peerPubKey, peerId, peerSignature, peerNonce, peerVersion, ownKey)`** 回到 P1 上运行。P1 重复相同的 ECDH/HKDF 派生过程，重新计算 `session_id`，并验证 P2 在该值上的签名（失败时返回 `INVALID_SIGNATURE`）。成功时，P1 将自己的两个会话密钥副本重新包裹为标记为 `authentication_complete = true` 的 arc，并使用其身份对 `session_id` 进行签名。
4. **`authenticationComplete(peerSignature, sharedKeys)`** 在 P2 上运行。P2 从 `finish` 中获取 P1 的签名，根据共享密钥 arc 中记录的 `session_id` 对其进行验证，并将自己的 arc 翻转标记为 `authentication_complete = true`，从而完成双向认证。

版本协商是内置的：P2 返回的协商版本不高于 P1 通告的版本，而 `finish` 在 `peerVersion` 大于 P1 在 `create` 中提供的版本时返回 `INCOMPATIBLE_PROTOCOL_VERSION` 并拒绝。

### 40.12.3 参考实现

`system/authgraph/` 下的 Rust crate 对协议进行了分解，使得 TEE 厂商可以复用协议逻辑，同时替换自己的原语：

- `system/authgraph/core/` 包含与密码学无关的协议引擎。`system/authgraph/core/src/keyexchange.rs` 实现了 `create`/`init`/`finish`/`authenticationComplete` 状态机，并定义了上面提到的 HKDF 上下文字符串；`arc.rs` 处理 arc 密封，`key.rs` 处理密钥和身份类型，`traits.rs` 定义了后端需要提供的 `Device`、`EcDh`、`Hkdf` 和 `Sha256` 抽象。该 crate 是 `#![no_std]` 的，因此可以运行在安全世界的 TA 内部。
- `system/authgraph/boringssl/` 提供了基于 BoringSSL 的默认密码学特性实现；合作伙伴可以替换为自己的 AES-GCM、ECDH 和 RNG。
- `system/authgraph/hal/` 是将引擎暴露为 `IAuthGraphKeyExchange` Binder 服务的胶水层，在 AIDL 类型和内部 `authgraph_core` 类型之间进行转换。
- `system/authgraph/wire/` 定义了各 crate 共享的 CBOR 有线格式类型和错误码。

### 40.12.4 谁使用 AuthGraph

AuthGraph 不直接被应用调用；它支撑着需要进入不同安全域通道的高级安全服务：

- **SecretKeeper**。第 40.5.7 节中介绍的 SecretKeeper HAL 将 pVM 秘密存储在更高权限域中，因此其请求/响应 CBOR 协议必须加密。`ISecretkeeper.aidl`（`hardware/interfaces/security/secretkeeper/aidl/android/hardware/security/secretkeeper/ISecretkeeper.aidl`）导入了 `IAuthGraphKeyExchange` 并暴露了 `getAuthGraphKe()`；pVM 客户端充当 P1，SecretKeeper 充当 P2，由此产生的会话密钥保护后续每一条 SecretManagement 消息。其参考实现位于 `system/secretkeeper/`，正是为此步骤复用了 `system/authgraph/` 的 crate。
- **SEE AuthMgr**。安全执行环境授权管理器 `IAuthMgrAuthorization`（`hardware/interfaces/security/see/authmgr/aidl/android/hardware/security/see/authmgr/IAuthMgrAuthorization.aidl`）在 pVM 客户端能够访问 TEE 中托管的可信 HAL 之前对其进行认证和授权——即第 40.10.4 节中的 VM 内信任根模型。它*不*运行 AuthGraph AKE 握手。相反，它通过基于 DICE 的挑战-响应方式对 AuthMgr 前端（pVM 中）向 AuthMgr 后端（TEE 中）进行认证：`initAuthentication` 返回一个 32 字节的挑战，`completeAuthentication` 验证前端对 `SignedConnectionRequest`（该请求绑定了挑战）的签名是否与存储的 DICE 策略一致，验证前端的 DICE 证书链并执行回滚保护。它从 AuthGraph 复用的是 DICE 证书链和密钥*类型*——`authgraph_core::key` 中的如 `CertChain`、`DiceChainEntry`、`EcSignKey`、`EcVerifyKey`、`InstanceIdentifier` 和 `Policy`，以及 `EcDsa`/`Rng` 特性——而不是 AuthGraph 的 create/init/finish 密钥交换、共享密钥派生或会话上下文。

这两个消费者以不同方式使用 AuthGraph。SecretKeeper 运行完整的、供应商可插拔的、支持 DICE 的 AKE，使两个互不信任的 Android 安全域无需共享传输层或预共享秘密即可协商会话密钥。SEE AuthMgr 仅借用 AuthGraph 的 DICE 证书链和密钥类型，用于其自身的基于 DICE 的认证协议。
## 40.13 external/keyattestation：依赖方验证库

第 40.4.7 节介绍了密钥证明（key attestation）的*生产者*端：在安全硬件中生成密钥，KeyMint 发出一个证书链，其叶子证书携带一个描述密钥属性和设备已验证启动状态的 `KeyDescription` 扩展。然后，依赖方（relying party）需要*验证*该链：服务器、企业注册后端或其他应用将链验证回受信任根，解析证明扩展，并决定是否信任该密钥。历史上，每个验证方都重新实现了该逻辑，且常常不完美。

`external/keyattestation` 是 AOSP 中存放该验证方代码的位置。它是一个小型 Kotlin 库（`java_library` 名称为 `keyattestation`，在 `external/keyattestation/Android.bp` 中声明），用于代表依赖方解析和验证 Android 密钥证明证书链。入口点是 `Verifier` 类（`external/keyattestation/src/main/kotlin/Verifier.kt`），通过调用方提供的三个来源（一组信任锚、一组已撤销证书的序列号以及一个时间源）构造，并暴露一个单一的 `verify(chain)` 方法：

```kotlin
val verifier = Verifier(
  { setOf(TrustAnchor(rootCertificate, null)) },  // trust anchors
  { setOf<String>() },                            // revoked serials
  { Instant.now() },                              // time source
)
val result = verifier.verify(certificateChain)
```

`verify` 返回一个密封类 `VerificationResult`：`Success`（携带被证明的公钥、挑战值、安全级别、已验证启动状态和设备身份），或几种失败状态之一（`PathValidationFailure`、`ChainParsingFailure`、`ChallengeMismatch`、`ExtensionParsingFailure`、`ExtensionConstraintViolation`）。除了基本的路径验证外，它还强制执行证明特定的不变量：密钥的 `origin` 必须为 `GENERATED`，且证明安全级别必须等于 KeyMint 安全级别。

该库的设计有两个选择。验证通过自定义的 JCA 提供程序（provider）进行，而不是标准的 PKIX 验证器。`KeyAttestationProvider`（`external/keyattestation/src/main/kotlin/provider/KeyAttestationProvider.kt`）注册了一个名为 `"KeyAttestation"` 的 `CertPathValidator` 算法，由 `KeyAttestationCertPathValidator`（`external/keyattestation/src/main/kotlin/provider/KeyAttestationCertPathValidator.kt`）支持。该类之所以存在，是因为较旧的设备发出的链并不完全符合 RFC 5280，因此无法由 JDK 内置的 `PKIXCertPathValidator` 验证；自定义验证器特意对这些链更加宽松。撤销处理由一个 `PKIXRevocationChecker` 子类 `RevocationChecker`（`external/keyattestation/src/main/kotlin/provider/RevocationChecker.kt`）完成，对于任何十六进制序列号出现在调用方提供的已撤销集合中的证书，该检查器都会使其失败。另一个选择是该库省略了什么：它只提供验证逻辑和一组已知的根证书（`external/keyattestation/roots.json`）。获取实时撤销列表（来自 Android 证明状态端点）并提供信任锚是调用方的职责，这使得该库不依赖于网络和策略。

这是与 KeyMint 生产者路径相对应的验证方。KeyMint 在 TEE 或 StrongBox 内生成链；`keyattestation` 是依赖方链接进来检查该链的库。该模块对 `frameworks/base/core/java` 和供应商子包可见（根据其 `Android.bp` 的 `visibility` 列表），因此多个调用方共享一个实现，而不是各自编写。
## 40.14 Weaver：抗节流（Throttle-Resistant）的机密槽位

Gatekeeper（第 40.6.1 节）在 TEE 内部验证知识因子并进行节流（throttling）。Weaver 是支撑该节流机制并将凭证与基于文件的加密（file-based encryption）绑定的存储原语。它提供一个固定的 *slot（槽位）* 数组，每个槽位存放一个键值对（key-value pair），只有提供正确的密钥才能读回对应的值。锁屏流程将一个由合成密码派生（synthetic-password-derived）的机密存储为 Weaver 的值，其键由用户凭证派生，因此只有当提供凭证且每槽位的节流机制允许时，加密密钥材料才会被释放。

HAL 合约位于 `hardware/interfaces/weaver/aidl/android/hardware/weaver/IWeaver.aidl`。它刻意保持小巧：`getConfig()` 报告槽位数和键/值的大小（建议至少 64 个槽位、16 字节的键和值）；`write()` 幂等地覆写一个槽位；`read(slotId, key)` 返回一个 `WeaverReadResponse`，其 `WeaverReadStatus` 为 `OK`（附带值）、`INCORRECT_KEY`、`THROTTLE` 或 `FAILED`；`getTimeout(slotId)` 报告剩余的节流时间。AIDL 明确规定了实现必须遵守的节流规则：节流是按槽位的，失败计数必须在重启后持久化，被节流的读取不能泄露任何信息且不能改变失败计数，密钥比较必须是恒定时间（constant-time）。有一条规则容易被忽略：失败计数必须在 *检查密钥之前* 递增，并且仅在成功时清零，这样攻击者就无法在不被计数的情况下尝试密钥。

`system/weaver` 是实现该合约的 Rust *参考 TA 和 HAL 服务*（它本身不是 HAL 接口，后者位于 `hardware/interfaces/weaver` 下）。核心逻辑是 `system/weaver/ta/src/lib.rs` 中的 `WeaverTa`，它在安全环境内运行并处理由 `system/weaver/hal/src/lib.rs` 中的 HAL 服务转发的 CBOR 编码请求。每个 `Slot` 存储其 `slot_key`、`slot_value`、`failure_counter` 和 `last_checked_timestamp`。节流策略是该文件中的 `TIMEOUT_TABLE`：失败 0–4 次无延迟，之后超时急剧增长（5 次失败时 1 分钟，然后 5/15/30/90 分钟，接着是小时、天，最终是年），一旦表格用完，后续尝试返回超时 `i64::MAX`。槽位必须在重启后以及不可信恢复出厂设置（值被清除）后仍然持久化，因此无法通过重启来重置节流。这是第 40.6.1 节针对 Gatekeeper 描述的内 TEE 节流的硬件后端对应物。

```mermaid
flowchart TD
    LS["LockSettingsService<br/>(normal world)"] -->|"read(slotId, key)"| HAL["Weaver HAL service<br/>(system/weaver/hal)"]
    HAL -->|"CBOR request"| TA["WeaverTa<br/>(system/weaver/ta, secure env)"]
    TA -->|"check throttle, then<br/>compare key constant-time"| SLOT["Persistent slot<br/>(key, value, failure_counter)"]
    SLOT -->|"OK + value, or<br/>INCORRECT_KEY / THROTTLE + timeout"| HAL
    HAL -->|"WeaverReadResponse"| LS
```

合约中最新的新增是 `warmUp()`，一个在 Weaver AIDL v3 中新增的 `oneway` 提示（位于 `hardware/interfaces/weaver/aidl`，而非 `system/weaver` 中）。它传达读或写操作可能在几秒内发生（例如当用户开始输入 PIN 时），因此当安全硬件处于低功耗状态时，实现可以异步地开始过渡到就绪状态，从而减少即将到来的凭证检查的延迟。这纯粹是建议性的：读和写仍然必须能在没有先调用 `warmUp()` 的情况下正常工作，没有对应的冷却调用（实现在空闲超时后重新进入低功耗，建议为五秒），并且在不适用的地方该方法可以是空操作。
## 40.15 Keystore 证书后处理器（Keystore Certificate Post-Processor）

第 40.4.7 节描述了 Keystore 为硬件支持的密钥返回的证明证书链，第 40.13 节介绍了 `external/keyattestation`，即依赖方用来验证该链的库。Android 17 在*签发*侧添加了一个挂钩：在 Keystore 组装完证书链后，它可以将该链交给一个已注册的服务，该服务返回一个替换链。平台部分是一个 AIDL 合约加一个服务查找；实际的后处理工作留给任何以固定名称注册的服务。

该合约是 `IKeystoreCertificatePostProcessor`，位于包 `android.security.postprocessor` 中（`system/security/keystore2/aidl/android/security/postprocessor/IKeystoreCertificatePostProcessor.aidl`）。它有一个方法 `processKeystoreCertificates(in CertificateChain)`，该方法接受一个 `CertificateChain`（即一个 `leafCertificate` 加上由连接在一起的 DER 编码的中间证书和根证书组成的 `remainingChain`），并返回一个替换的 `CertificateChain`。实现服务派生自生成的 `BnKeystoreCertificatePostProcessor`。

Keystore 实际上会调用此挂钩，但仅在一条狭窄的路径上，并且仅当设置了运行时标志时。该调用位于 `system/security/keystore2/src/security_level.rs` 中处理使用 RKP 提供的证明密钥（`AttestationKeyInfo::RkpdProvisioned`）证明的密钥的分支中。该分支检查系统属性 `remote_provisioning.use_cert_processor`（默认值为 `false`）；当该属性被设置时，它会从 `postprocessor_client` 辅助 crate（`system/security/keystore2/postprocessor_client/src/lib.rs`）调用 `process_certificate_chain`，而不是仅仅将 RKP 链附加到结果中。Keystore 在启动时或对于常见的证明路径不会绑定后处理器；它仅在此处且仅在标志后面按名称查找一个。

辅助 crate 是进行查找的地方。`process_certificate_chain` 将叶证书和剩余证书打包成一个 `CertificateChain`，然后调用 `binder::wait_for_interface("rkp_cert_processor.service")` 来查找已注册的后处理器，并在其上调用 `processKeystoreCertificates`。服务名称是硬编码的，查找在工作线程上运行，超时时间为 5 秒，并且采用故障开放（fail-open）策略：成功时返回的链替换原始链，如果出现任何错误（超时、服务缺失或服务特定错误），辅助工具会记录警告并回退到原始 Keystore 链。超时会锁定一个进程范围的标志，使得 Keystore 停止重试查找，直到下次重启。因此，该挂钩是一个已注册的服务合约，Keystore 按名称查询它，而不是一个后处理器链或由调用者提供的回调。

```mermaid
flowchart TD
    GEN["generate_key<br/>(RkpdProvisioned branch,<br/>security_level.rs)"] -->|"remote_provisioning.use_cert_processor set?"| CHECK{"flag on?"}
    CHECK -->|"no"| APPEND["append RKP chain to result<br/>(original behavior)"]
    CHECK -->|"yes"| HELPER["process_certificate_chain<br/>(postprocessor_client)"]
    HELPER -->|"wait_for_interface<br/>(rkp_cert_processor.service)"| SVC["registered post-processor<br/>(BnKeystoreCertificatePostProcessor)"]
    SVC -->|"processKeystoreCertificates<br/>(CertificateChain)"| HELPER
    HELPER -->|"success: replacement chain"| RESULT["result.certificateChain"]
    HELPER -->|"timeout / error: fall back"| RESULT
```

### 40.15.1 DroidfoodAttestationFixer：一个受标志控制的参考消费者

AOSP 附带了一个该挂钩的使用者，即 `packages/services/DroidfoodAttestationFixer`，这是一个构建二进制文件 `rkp_cert_processor` 的 Rust 服务。它旨在用于内部测试（dogfood）和测试设备，这些设备的工厂预置证明链需要修复，而非用于生产环境。`main.rs` 使用 `binder::register_lazy_service("rkp_cert_processor.service", ...)` 在预期名称下注册实现，因此当 Keystore 查找该服务时会按需启动。`lib.rs` 实现了 `processKeystoreCertificates`，通过对现有的叶证书和链进行 base64 编码，通过一个基于 libcurl 的小型 C++ 客户端（`src/curl`）将它们 POST 到服务器，并返回服务器的替换链；在解码或服务器错误时，它会返回一个服务特定的错误，这会使 Keystore 保持使用原始链。

构建将其作为 `system_ext` 组件（`Android.bp`）：`rust_binary` 是 `system_ext_specific`，其初始化脚本 `droidfoodattestation.rc` 安装了一个运行 `/system_ext/bin/rkp_cert_processor` 的服务，声明了 `interface aidl rkp_cert_processor.service`，并且是 `oneshot` 和 `disabled`（由服务管理器按需启动，而非在启动时启动）。整个包受一个 aconfig 标志 `android.security.postprocessor.droidfood_attestation_bringup`（`droidfood_attestation_flags.aconfig`，命名空间 `hardware_backed_security`，bug 361877215）控制，该标志声明为 `is_fixed_read_only`，因此在构建时固定，且容器为 `system_ext`。该标志控制包的发布；`remote_provisioning.use_cert_processor` 属性控制 Keystore 是否尝试查找。DroidfoodAttestationFixer 是后处理器合约的一个参考实现；可重用的平台新增部分是 `IKeystoreCertificatePostProcessor` AIDL 和 Keystore 中的命名服务查找，任何供应商服务都可以替代实现它。
## 40.16 动手尝试

本节提供动手练习，用于探索 Android 的安全子系统。

### 练习 40.1：检查 SELinux 策略

构建 sepolicy 并检查其内容：

```bash
# In the AOSP source tree
cd system/sepolicy

# List all types defined in public policy
grep '^type ' public/*.te | sort

# Count neverallow rules
grep -c 'neverallow' private/*.te

# View the domain assigned to a specific app
grep 'untrusted_app' private/seapp_contexts
```

在运行的设备上：

```bash
# Check SELinux mode
adb shell getenforce

# View the SELinux context of a running process
adb shell ps -eZ | grep com.example.myapp

# View recent SELinux denials
adb shell dmesg | grep 'avc:  denied'

# Check file contexts
adb shell ls -Z /data/data/com.example.myapp/
```

### 练习 40.2：检查验证启动状态

```bash
# Check the verified boot state from userspace
adb shell getprop ro.boot.verifiedbootstate
# Output: green (locked, verified), yellow (locked, custom key),
#         orange (unlocked), red (verification failure)

# View the vbmeta digest
adb shell getprop ro.boot.vbmeta.digest

# Check device lock state
adb shell getprop ro.boot.vbmeta.device_state

# Examine AVB metadata on a partition image
avbtool info_image --image boot.img
```

### 练习 40.3：探索密钥库（Keystore）密钥

```bash
# List all Keystore aliases for the current user
adb shell cmd keystore2 list

# Generate a test key
# (In an Android app)
val keyGen = KeyPairGenerator.getInstance(
    KeyProperties.KEY_ALGORITHM_EC, "AndroidKeyStore")
keyGen.initialize(
    KeyGenParameterSpec.Builder("test_key",
        KeyProperties.PURPOSE_SIGN)
        .setDigests(KeyProperties.DIGEST_SHA256)
        .build())
val keyPair = keyGen.generateKeyPair()

# Check the security level of the key
adb shell dumpsys keystore2
```

### 练习 40.4：验证应用沙箱隔离

```bash
# Check the UID of a running app
adb shell ps -o USER,PID,NAME | grep com.example

# Try to access another app's data (should fail)
adb shell run-as com.example.app1 ls /data/data/com.example.app2/
# Output: ls: /data/data/com.example.app2/: Permission denied

# View seccomp filter status
adb shell cat /proc/<pid>/status | grep Seccomp
# Output: Seccomp:  2  (2 = filter mode)

# View the SELinux domain
adb shell cat /proc/<pid>/attr/current
# Output: u:r:untrusted_app:s0:c42,c256,c512,c768
```

### 练习 40.5：检查加密状态

```bash
# Check FBE status
adb shell getprop ro.crypto.state
# Output: encrypted

# Check which encryption type is in use
adb shell getprop ro.crypto.type
# Output: file

# List DE and CE directories
adb shell ls /data/system_de/0/
adb shell ls /data/system_ce/0/

# Check dm-default-key (metadata encryption)
adb shell dmctl table userdata
```

### 练习 40.6：测试网络安全配置

创建一个包含网络安全配置的测试应用：

```xml
<!-- res/xml/network_security_config.xml -->
<network-security-config>
    <base-config cleartextTrafficPermitted="false" />
    <domain-config>
        <domain>httpbin.org</domain>
        <pin-set>
            <pin digest="SHA-256">
                AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=
            </pin>
        </pin-set>
    </domain-config>
</network-security-config>
```

```xml
<!-- AndroidManifest.xml -->
<application
    android:networkSecurityConfig="@xml/network_security_config"
    ... >
```

然后进行测试：

```bash
# HTTP connection should fail (cleartext blocked)
# HTTPS to httpbin.org should fail (pin mismatch)
# HTTPS to other hosts should succeed
```

### 练习 40.7：检查 Trusty 服务

```bash
# On a Trusty-enabled device, check for the Trusty IPC device
adb shell ls -la /dev/trusty-ipc-dev0

# View running Trusty HAL services
adb shell dumpsys -l | grep -i trusty

# Check KeyMint HAL instance
adb shell service check android.hardware.security.keymint.IKeyMintDevice/default

# View Gatekeeper HAL
adb shell service check android.hardware.gatekeeper.IGatekeeper/default
```

### 练习 40.8：审计 SELinux 策略变更

练习 audit2allow 工作流程：

```bash
# 1. Capture denials
adb shell dmesg | grep 'avc:  denied' > /tmp/denials.txt

# 2. Generate candidate allow rules
audit2allow -i /tmp/denials.txt

# 3. NEVER blindly apply! Instead:
#    - Determine if the access is legitimate
#    - If so, create a specific type for the target
#    - Write a minimal allow rule
#    - Add appropriate neverallow tests

# 4. Rebuild sepolicy
cd system/sepolicy
mmm .
```

### 练习 40.9：追踪密钥生成过程（贯穿整个技术栈）

使用系统追踪来跟踪从应用到 TEE（可信执行环境）的密钥生成过程：

```bash
# Enable tracing
adb shell atrace --async_start -b 65536 aidl hal

# In your app: generate a KeyStore key

# Collect trace
adb shell atrace --async_stop -z > /tmp/trace.html

# Or use perfetto for more detailed tracing
adb shell perfetto --txt -c - <<EOF
buffers { size_kb: 65536 }
data_sources {
    config {
        name: "android.gpu.memory"
    }
}
data_sources {
    config {
        name: "android.surfaceflinger.frametimeline"
    }
}
duration_ms: 10000
EOF
```

### 练习 40.10：构建并刷写自定义 AVB 密钥

仅用于开发目的，在已解锁的设备上：

```bash
# Generate a new RSA 4096 key pair
openssl genrsa -out custom_key.pem 4096

# Extract the public key for embedding
avbtool extract_public_key --key custom_key.pem --output custom_key.bin

# Sign a boot image
avbtool add_hash_footer \
    --image boot.img \
    --partition_size $((64 * 1024 * 1024)) \
    --partition_name boot \
    --key custom_key.pem \
    --algorithm SHA256_RSA4096

# Sign the vbmeta image
avbtool make_vbmeta_image \
    --output vbmeta.img \
    --key custom_key.pem \
    --algorithm SHA256_RSA4096 \
    --include_descriptors_from_image boot.img

# Flash (requires unlocked bootloader)
fastboot flash vbmeta vbmeta.img
fastboot flash boot boot.img
```

### 练习 40.11：为新守护进程编写自定义 SELinux 策略

本练习将逐步指导如何为一个假设的新系统守护进程 `my_daemon` 从头创建 SELinux 策略。

**第 1 步：创建类型定义**（`system/sepolicy/public/my_daemon.te`）：
```te
# Type for the my_daemon process
type my_daemon, domain;

# Type for the executable
type my_daemon_exec, exec_type, file_type, system_file_type;
```

**第 2 步：创建私有策略**（`system/sepolicy/private/my_daemon.te`）：
```te
# Domain transition from init
init_daemon_domain(my_daemon)

# Allow access to its own data directory
type my_daemon_data_file, file_type, data_file_type;
allow my_daemon my_daemon_data_file:dir create_dir_perms;
allow my_daemon my_daemon_data_file:file create_file_perms;

# Allow binder communication with system_server
binder_use(my_daemon)
binder_call(my_daemon, system_server)

# Allow reading system properties
get_prop(my_daemon, system_prop)

# Allow network access (if needed)
net_domain(my_daemon)
```

**第 3 步：添加 file_contexts**：
```
/system/bin/my_daemon  u:object_r:my_daemon_exec:s0
/data/misc/my_daemon(/.*)? u:object_r:my_daemon_data_file:s0
```

**第 4 步：添加 service_contexts**（如果注册了 Binder 服务）：
```
my_daemon_service  u:object_r:my_daemon_service:s0
```

**第 5 步：构建并验证**：
```bash
mmm system/sepolicy
# Check for neverallow violations
# Deploy and test
```

### 练习 40.12：分析认证流程

追踪从屏幕解锁到密钥可用的完整流程：

```bash
# Enable verbose Keystore logging
adb shell setprop log.tag.keystore2 VERBOSE

# Monitor the authentication flow
adb logcat -s keystore2:* GateKeeper:* Fingerprint:*

# Lock and unlock the device, then search for:
# - GateKeeper: verify() calls
# - HardwareAuthToken generation
# - Keystore2: addAuthToken() calls
# - Super key unlocking
```

### 练习 40.13：衡量安全攻击面

量化与安全相关的代码量：

```bash
# Count SELinux rules
grep -c 'allow ' system/sepolicy/private/*.te
grep -c 'neverallow' system/sepolicy/private/*.te

# Count Keystore2 source lines
wc -l system/security/keystore2/src/*.rs

# List all AIDL security interfaces
find hardware/interfaces/security -name "*.aidl" | wc -l
find hardware/interfaces/biometrics -name "*.aidl" | wc -l

# Count AVB source lines
wc -l external/avb/libavb/*.c external/avb/libavb/*.h
```

### 练习 40.14：在真实设备上检查验证启动

```bash
# Dump the full vbmeta information
adb pull /dev/block/by-name/vbmeta vbmeta.img
avbtool info_image --image vbmeta.img

# The output will show:
# - Algorithm: SHA256_RSA4096 (or similar)
# - Rollback index: <value>
# - Release string: "avbtool ..."
# - Descriptors:
#   - Hash descriptor for boot
#   - Hashtree descriptor for system
#   - Chain partition descriptor for vendor

# Check the dm-verity status at runtime
adb shell cat /proc/device-mapper/verity/status
# Or on newer kernels:
adb shell dmctl status system
```

### 练习 40.15：探索硬件支持的密钥属性

```java
// In an Android app, generate a key and inspect its properties
KeyGenParameterSpec spec = new KeyGenParameterSpec.Builder(
    "test_hwbound_key",
    KeyProperties.PURPOSE_SIGN | KeyProperties.PURPOSE_VERIFY)
    .setDigests(KeyProperties.DIGEST_SHA256)
    .setAlgorithmParameterSpec(new ECGenParameterSpec("secp256r1"))
    .setIsStrongBoxBacked(true)  // Request StrongBox
    .setUserAuthenticationRequired(true)
    .setUserAuthenticationValidityDurationSeconds(30)
    .setAttestationChallenge("my_challenge".getBytes())
    .build();

KeyPairGenerator kpg = KeyPairGenerator.getInstance(
    KeyProperties.KEY_ALGORITHM_EC, "AndroidKeyStore");
kpg.initialize(spec);
KeyPair kp = kpg.generateKeyPair();

// Inspect the attestation certificate chain
KeyStore ks = KeyStore.getInstance("AndroidKeyStore");
ks.load(null);
Certificate[] chain = ks.getCertificateChain("test_hwbound_key");
// chain[0] = attestation cert (contains key properties in extension)
// chain[1..n] = intermediate + root certs

// Parse the attestation extension (OID 1.3.6.1.4.1.11129.2.1.17)
// to read:
// - Security level (TEE or StrongBox)
// - Verified boot state
// - OS version and patch level
// - Key properties (algorithm, purpose, auth requirements)
```

---
## 摘要

Android 的安全性并非单一功能，而是一套环环相扣的机制组合，每一层都提供防御，即使相邻层被攻破：

| 层级 | 机制 | 防御对象 |
|-------|-----------|-----------------|
| 硬件 | 信任根、TEE、StrongBox | 物理攻击、密钥提取 |
| 启动 | AVB、dm-verity | 操作系统篡改、回滚攻击 |
| 内核 | SELinux、seccomp、命名空间 | 权限提升、策略绕过 |
| 存储 | FBE、元数据加密 | 关机设备的数据窃取 |
| 框架 | Keystore2、权限、应用沙箱 | 应用间攻击、未授权访问 |
| 网络 | NSC、证书绑定、CT | 中间人攻击、流量拦截 |
| 用户认证 | Gatekeeper、生物识别 | 未授权的物理访问 |

关键洞察在于，这些层级并非互斥——它们是**累积**的。攻击者必须同时攻破所有层级才能完全控制设备。每一层都假设其下层可能部分受损，并提供独立保护。Android 17 将同样的理念延伸至新领域：后量子签名（post-quantum signatures）防范未来的加密破译，将信任根 HAL 移入受保护的 VM 中，缩小了可触及它们的主机攻击面。

### 关键源文件参考

| 路径 | 组件 | 语言 |
|------|-----------|---------|
| `system/sepolicy/` | SELinux 策略 | SELinux TE |
| `system/sepolicy/public/` | 导出的类型与属性 | SELinux TE |
| `system/sepolicy/private/` | 平台私有策略 | SELinux TE |
| `system/sepolicy/vendor/` | 供应商 HAL 策略 | SELinux TE |
| `external/avb/` | Android 验证启动 | C |
| `external/avb/libavb/` | AVB 核心库 | C |
| `external/avb/avbtool.py` | AVB 构建工具 | Python |
| `system/security/keystore2/` | Keystore2 服务 | Rust |
| `system/security/keystore2/src/` | Keystore2 核心模块 | Rust |
| `system/security/keystore2/aidl/` | Keystore2 AIDL 接口 | AIDL |
| `system/core/trusty/` | Trusty HAL 集成 | Rust/C++ |
| `system/core/trusty/keymint/` | Trusty 的 KeyMint HAL | Rust |
| `system/core/trusty/gatekeeper/` | Trusty 的 Gatekeeper HAL | C++ |
| `system/core/trusty/confirmationui/` | Trusty 的确认 UI | C++ |
| `system/core/trusty/secretkeeper/` | SecretKeeper HAL | Rust |
| `system/core/trusty/confirmationui/` | Trusty ConfirmationUI HAL（链接 libteeui） | C++ |
| `system/teeui/libteeui/` | 受保护的确认渲染引擎 | C++ |
| `system/nvram/` | 访问控制的 NVRAM 参考 HAL | C++ |
| `hardware/interfaces/security/authgraph/aidl/` | AuthGraph AKE HAL 接口 | AIDL |
| `system/authgraph/` | AuthGraph AKE 参考实现 | Rust |
| `system/authgraph/core/src/keyexchange.rs` | AuthGraph 握手状态机 | Rust |
| `system/secretkeeper/` | SecretKeeper 参考实现 | Rust |
| `hardware/interfaces/security/see/authmgr/aidl/` | SEE AuthMgr 授权 HAL | AIDL |
| `system/core/trusty/libtrusty/` | Trusty 的 IPC 库 | C |
| `trusty/` | Trusty TEE 操作系统 | C |
| `trusty/kernel/` | Trusty 内核（Little Kernel） | C |
| `trusty/user/` | Trusty 用户空间 TA | C |
| `system/vold/` | 卷守护进程（加密） | C++ |
| `system/vold/FsCrypt.cpp` | 基于文件的加密 | C++ |
| `system/vold/MetadataCrypt.cpp` | 元数据加密 | C++ |
| `system/vold/KeyStorage.cpp` | 密钥存储与封装 | C++ |
| `hardware/interfaces/biometrics/` | 生物识别 HAL | AIDL/C++ |
| `hardware/interfaces/biometrics/fingerprint/aidl/` | 指纹 HAL | AIDL |
| `hardware/interfaces/biometrics/face/aidl/` | 面部 HAL | AIDL |
| `hardware/interfaces/security/keymint/aidl/` | KeyMint HAL | AIDL |
| `system/keymint/common/src/crypto/mldsa.rs` | ML-DSA 后量子密钥（Android 17） | Rust |
| `system/keymint/ta/src/clock.rs` | KeyMint 托管的安全时钟 | Rust |
| `system/security/keystore2/src/remote_provisioning.rs` | RKP 路由与门控 | Rust |
| `system/security/keystore2/postprocessor_client/` | 认证证书后处理客户端 | Rust |
| `packages/services/DroidfoodAttestationFixer/` | RKP 证书后处理服务 | Rust/C++ |
| `frameworks/base/packages/NetworkSecurityConfig/` | 网络安全 | Java |