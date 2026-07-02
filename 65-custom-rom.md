# 第65章：自定义ROM指南

本章是本书的顶峰。我们将前62章所涵盖的全部内容——构建系统、init、HAL、系统服务、SystemUI、模拟器、安全、签名——融汇成一篇完整、端到端的实践指南：构建、定制、签名和分发一个功能完备的自定义ROM。

我们的目标设备是AOSP Goldfish模拟器（`sdk_phone64_x86_64`）。这是一个经过深思熟虑的选择：本书的每一位读者都可以访问一台能够运行模拟器的笔记本电脑或工作站，无需任何物理硬件。我们在此构建的所有内容——自定义设备树、覆盖层、应用、服务、启动动画、内核调优、HAL修改——同样适用于物理设备；只有`BoardConfig.mk`和内核二进制文件会有所不同。

本章中的每个文件路径、每一条命令和每一段代码片段都已在Android 17（`android17-release`）AOSP源代码树上验证通过。在引用源文件时，我们会给出其完整的树内相对路径，以便您在自己的检出环境中跟随操作。

---
## 65.1 规划你的自定义 ROM（Custom ROM）

### 65.1.1 什么是「自定义 ROM（Custom ROM）」？
自定义 ROM 是一种经过修改的 Android 构建，它更改了以下一个或多个层面：

| 层面 | 示例 | 复杂度 |
|-------|----------|------------|
| 产品配置 | 品牌标识、默认应用、壁纸 | 低 |
| 资源叠加 | 状态栏颜色、快速设置布局、配置标志 | 低 |
| 预构建应用 | 添加/移除捆绑 APK | 低 |
| 框架行为 | 新的系统服务、修改的 API | 中 |
| SystemUI | 自定义状态栏、导航、主题 | 中 |
| 开机动画 | 自定义启动画面 | 低 |
| 内核 | 自定义模块、调度器调优 | 高 |
| HAL | 自定义硬件抽象层 | 高 |
| 签名与分发 | 发布密钥、OTA 包 | 中 |

流行的社区 ROM（LineageOS，/e/OS，GrapheneOS，CalyxOS，PixelExperience）各自组合了所有这些层面的定制。在本章中我们将触及每个层面。

### 65.1.2 定义 ROM 的目标
在编写任何代码之前，回答以下问题：

1. **目的是什么？** 注重隐私？性能优化？企业管理？还是学习练习？

2. **目标设备是什么？** 我们使用模拟器（`goldfish`/`ranchu`）；真实设备需要厂商二进制文件和内核源码。

3. **安卓版本？** 我们从 AOSP `main` 分支构建，在撰写本文时，这是 Android 17（平台 SDK 37，最后稳定版本 17）。固定这些值的发布配置位于 `build/release/`；`build/release/flag_values/trunk_staging/RELEASE_PLATFORM_VERSION_LAST_STABLE.textproto` 包含 `"17"`，`RELEASE_PLATFORM_SDK_VERSION.textproto` 包含 `"37"`。

4. **品牌是什么？** 自定义 ROM 名称、型号字符串、构建指纹。

5. **默认搭载哪些应用？** 保留哪些 AOSP 应用，移除哪些，添加哪些第三方 APK？

6. **框架更改？** 新服务、修改的行为、配置变更。

### 65.1.3 我们将构建的 ROM
在本章中，我们将构建 **"AospBook ROM"** —— 一个包含以下内容的自定义 ROM：

- 继承自 Goldfish 的自定义设备配置
- 自定义品牌（产品名称、型号、构建指纹）
- 一个预构建的第三方应用
- 一个包含在系统映像中的自定义构建示例应用
- 一个运行时资源叠加（Runtime Resource Overlay），更改框架和 SystemUI 默认值
- 一个可通过 AIDL 访问的自定义系统服务
- 一个自定义开机动画
- SystemUI 主题修改
- 自定义签名密钥
- 一个 OTA 更新包
- 一个自定义内核模块
- 一个自定义 HAL 实现

### 65.1.4 架构概览

```mermaid
graph TD
    subgraph "AospBook ROM Architecture"
        A[device/AospBook/bookphone] --> B[AndroidProducts.mk]
        A --> C[device.mk]
        A --> D[BoardConfig.mk]
        A --> E[overlay/]
        A --> F[apps/]
        A --> G[services/]
        A --> H[bootanimation/]
        A --> I[sepolicy/]
        A --> J[hal/]

        C --> K["Inherits: device/generic/goldfish"]
        C --> L["PRODUCT_PACKAGES += ..."]
        C --> M["PRODUCT_COPY_FILES += ..."]

        D --> N["Inherits: BoardConfigCommon.mk"]

        E --> O["Framework RRO"]
        E --> P["SystemUI RRO"]

        F --> Q["Prebuilt APKs"]
        F --> R["Custom-built apps"]

        G --> S["BookService (AIDL)"]
    end
```

### 65.1.5 目录布局
以下是我们将在本章过程中创建的目录树：

```
device/AospBook/bookphone/
    AndroidProducts.mk
    bookphone.mk                  # product makefile
    BoardConfig.mk
    device.mk                     # device-level config
    overlay/
        frameworks/
            base/
                core/res/res/values/config.xml
        BookSystemUIOverlay/
            AndroidManifest.xml
            Android.bp
            res/values/config.xml
    apps/
        BookSampleApp/
            Android.bp
            AndroidManifest.xml
            src/...
            res/...
        prebuilt/
            BookReader/
                Android.bp
                BookReader.apk
    services/
        BookService/
            Android.bp
            aidl/...
            src/...
    bootanimation/
        desc.txt
        part0/
        part1/
    hal/
        booklight/
            Android.bp
            aidl/...
            default/...
    sepolicy/
        vendor/
            file_contexts
            bookservice.te
            booklight.te
    keys/
        releasekey.pk8
        releasekey.x509.pem
        platform.pk8
        platform.x509.pem
        shared.pk8
        shared.x509.pem
        media.pk8
        media.x509.pem
```

---
## 65.2 设置构建环境

### 65.2.1 硬件要求

构建 AOSP 对资源消耗较大。以下是硬件要求：

| 资源 | 最低要求 | 推荐配置 | 我们的设置 |
|----------|---------|-------------|-----------|
| 磁盘（源代码） | 250 GB | 400 GB | 500 GB SSD |
| 磁盘（含构建产物） | 400 GB | 600 GB+ | 1 TB NVMe |
| 内存（RAM） | 32 GB | 64 GB+ | 64 GB |
| CPU 核心数 | 4 | 16+ | 16 核 |
| 操作系统（OS） | Ubuntu 22.04+ | Ubuntu 24.04 LTS | Ubuntu 24.04 |
| 文件系统 | ext4（区分大小写） | ext4 | ext4 |

构建过程高度并行。每增加一个核心，完整构建耗时就能减少几分钟。内存是第二大关键因素——链接器（`lld`）以及 javac/d8 编译阶段每个并行任务会消耗 2-4 GB 内存。

关于构建工具链的说明：AOSP 自带宿主工具链预编译文件，因此你**不需要**从发行版安装 JDK 或 C/C++ 编译器。构建系统会使用树内的 OpenJDK（jdk21 为全局默认值，jdk25 也在树内用于可选工具链；参见 `build/soong/ui/build/config.go` 的 `ConfigJavaEnvironment`）和树内的 clang。下面列出的宿主软件包仅是为构建脚本调用所需的支持库和工具。

### 65.2.2 所需软件包（Ubuntu/Debian）

AOSP 构建系统依赖一组特定的宿主软件包。使用以下命令一次性安装它们：

```bash
# Update package lists
sudo apt-get update

# Essential build packages
sudo apt-get install -y \
    git-core gnupg flex bison build-essential \
    zip curl zlib1g-dev libc6-dev-i386 \
    x11proto-core-dev libx11-dev lib32z1-dev \
    libgl1-mesa-dev libxml2-utils xsltproc unzip \
    fontconfig libncurses5 procps python3 python3-pip \
    rsync libssl-dev

# For 64-bit hosts running 32-bit prebuilts
sudo apt-get install -y \
    lib32ncurses-dev lib32readline-dev lib32z1-dev

# For emulator GPU acceleration
sudo apt-get install -y \
    libvulkan-dev mesa-vulkan-drivers \
    libpulse0 libgl1

# For kernel building (if needed)
sudo apt-get install -y \
    bc cpio kmod libelf-dev

# Python dependencies (some build scripts require specific versions)
sudo apt-get install -y \
    python3-protobuf python3-setuptools
```

### 65.2.3 安装 `repo` 工具

`repo` 工具负责协调横跨数百个 AOSP 仓库的 Git 操作：

```bash
# Create a bin directory in your home directory
mkdir -p ~/bin

# Download the repo launcher
curl https://storage.googleapis.com/git-repo-downloads/repo > ~/bin/repo

# Make it executable
chmod a+x ~/bin/repo

# Add to PATH (add to ~/.bashrc for persistence)
export PATH=~/bin:$PATH

# Verify installation
repo version
```

`repo` 启动器是一个 Python 脚本，用于从 Google 仓库引导完整的 `repo` 工具。它需要 Python 3.6 或更高版本。

### 65.2.4 初始化 AOSP 树

```bash
# Create your working directory
mkdir -p ~/aosp && cd ~/aosp

# Initialize the repo with the main branch
repo init -u https://android.googlesource.com/platform/manifest \
    -b main \
    --partial-clone \
    --clone-filter=blob:limit=10M

# Sync all repositories (this takes 1-3 hours on a fast connection)
repo sync -c -j$(nproc) --no-tags --no-clone-bundle
```

关键标志说明：

| 标志 | 用途 |
|------|---------|
| `-b main` | 跟踪 `main` 开发分支 |
| `--partial-clone` | 启用 Git 部分克隆（节省磁盘空间） |
| `--clone-filter=blob:limit=10M` | 初始仅下载 10 MB 以下的 blob |
| `-c` | 仅同步当前分支 |
| `-j$(nproc)` | 在所有 CPU 核心上并行处理 |
| `--no-tags` | 跳过 Git 标签（节省时间/空间） |
| `--no-clone-bundle` | 跳过捆绑文件（有时更快） |

### 65.2.5 完整安装脚本

以下是一个完整的幂等安装脚本，你可以在全新 Ubuntu 22.04 机器上运行：

```bash
#!/bin/bash
# setup_aosp_build_env.sh -- Complete AOSP build environment setup
# Usage: sudo ./setup_aosp_build_env.sh

set -euo pipefail

echo "=== AOSP Build Environment Setup ==="

# 1. System packages
echo "[1/6] Installing system packages..."
apt-get update -qq
apt-get install -y -qq \
    git-core gnupg flex bison build-essential \
    zip curl zlib1g-dev libc6-dev-i386 \
    x11proto-core-dev libx11-dev lib32z1-dev \
    libgl1-mesa-dev libxml2-utils xsltproc unzip \
    fontconfig libncurses5 procps python3 python3-pip \
    rsync libssl-dev bc cpio kmod libelf-dev \
    lib32ncurses-dev lib32readline-dev lib32z1-dev \
    python3-protobuf python3-setuptools \
    libvulkan-dev mesa-vulkan-drivers libpulse0 libgl1

# 2. Java toolchain note
echo "[2/6] Java toolchain..."
# No host JDK install is needed: the AOSP build uses its in-tree prebuilt
# OpenJDK (prebuilts/jdk/jdk21, with jdk25 also in-tree) and sets JAVA_HOME
# itself when you source build/envsetup.sh and run lunch.

# 3. Configure Git
echo "[3/6] Configuring Git..."
git config --global user.email "${GIT_EMAIL:-builder@example.com}"
git config --global user.name "${GIT_NAME:-AOSP Builder}"
git config --global color.ui auto

# 4. Install repo
echo "[4/6] Installing repo tool..."
REPO_BIN="/usr/local/bin/repo"
if [ ! -f "$REPO_BIN" ]; then
    curl -s https://storage.googleapis.com/git-repo-downloads/repo > "$REPO_BIN"
    chmod a+x "$REPO_BIN"
fi
echo "repo version: $(repo version 2>/dev/null | head -1)"

# 5. Set up ccache (optional but recommended)
echo "[5/6] Configuring ccache..."
apt-get install -y -qq ccache
echo 'export USE_CCACHE=1' >> /etc/profile.d/aosp.sh
echo 'export CCACHE_EXEC=/usr/bin/ccache' >> /etc/profile.d/aosp.sh
echo 'export CCACHE_DIR=$HOME/.ccache' >> /etc/profile.d/aosp.sh
ccache -M 50G

# 6. Kernel tuning for large builds
echo "[6/6] Tuning kernel parameters..."
# Increase file watcher limit (build system uses inotify)
echo 'fs.inotify.max_user_watches=524288' >> /etc/sysctl.d/99-aosp.conf
# Increase open file limit
echo '* soft nofile 65536' >> /etc/security/limits.d/99-aosp.conf
echo '* hard nofile 65536' >> /etc/security/limits.d/99-aosp.conf
sysctl -p /etc/sysctl.d/99-aosp.conf

echo ""
echo "=== Setup Complete ==="
echo "Next steps:"
echo "  1. mkdir ~/aosp && cd ~/aosp"
echo "  2. repo init -u https://android.googlesource.com/platform/manifest -b main"
echo "  3. repo sync -c -j\$(nproc)"
echo "  4. source build/envsetup.sh"
echo "  5. lunch <target>"
echo "  6. m"
```

### 65.2.6 设置 ccache

编译器缓存 `ccache` 能大幅减少重新构建的时间。在完成首次完整构建（约 2-4 小时）后，仅修改少量文件的增量构建可在几分钟内完成。

```bash
# Set cache size (50 GB is reasonable for AOSP)
export USE_CCACHE=1
export CCACHE_EXEC=/usr/bin/ccache
export CCACHE_DIR=$HOME/.ccache
ccache -M 50G

# Add to ~/.bashrc for persistence
cat >> ~/.bashrc << 'EOF'
export USE_CCACHE=1
export CCACHE_EXEC=/usr/bin/ccache
export CCACHE_DIR=$HOME/.ccache
EOF
```

构建后检查缓存统计信息：

```bash
ccache -s
# Example output:
# cache hit (direct)                 123456
# cache hit (preprocessed)            12345
# cache miss                          23456
# cache hit rate                     84.56 %
```

### 65.2.7 初始化构建环境

每次打开新 shell 时，需要初始化构建环境：

```bash
cd ~/aosp

# Source the environment setup script
# Real file: build/make/envsetup.sh
source build/envsetup.sh

# This provides:
#   lunch    - Select a build target
#   m        - Build (make) from the tree root
#   mm       - Build from the current directory
#   mmm      - Build from a specified directory
#   croot    - cd to the tree root
#   godir    - Go to the directory containing a file
```

`envsetup.sh` 脚本（位于 `build/make/envsetup.sh`）会用构建所需的函数和环境变量来设置 shell。它会扫描所有 `device/*/` 和 `vendor/*/` 目录中的 `vendorsetup.sh` 文件并加载它们，从而注册额外的 `lunch` 目标。

### 65.2.8 理解 Lunch 目标

```bash
# Run lunch with no arguments for an interactive menu, or list the pieces
# of a target with the envsetup helpers:
list_products   # every product (TARGET_PRODUCT) the tree knows about
list_releases   # release configs (trunk_staging, next, ...)
list_variants   # user, userdebug, eng

# Select the emulator target (what we will base our ROM on)
lunch sdk_phone64_x86_64-trunk_staging-userdebug
```

`list_products`、`list_releases` 和 `list_variants` 定义在 `build/make/envsetup.sh` 中；`lunch` 本身接受完整拼写的 `<product>-<release>-<variant>` 字符串，如果不带参数则打印菜单。

一个 lunch 目标的格式为 `<product>-<release>-<variant>`：

| 组件 | 值 | 说明 |
|-----------|--------|-------------|
| 产品（Product） | `sdk_phone64_x86_64` | 在 `AndroidProducts.mk` 中定义 |
| 发布配置（Release） | `trunk_staging` | 发布配置 |
| 变体（Variant） | `userdebug` | `user`、`userdebug` 或 `eng` |

三种构建变体控制可调试性：

| 变体 | `ro.debuggable` | `adb` | Root | 用途 |
|---------|-----------------|-------|------|----------|
| `user` | 0 | 默认关闭 | 否 | 生产/发布 |
| `userdebug` | 1 | 开启 | adb root | 开发（行为接近生产） |
| `eng` | 1 | 开启 | 始终 root | 全面开发/调试 |

对于我们的自定义 ROM，我们将创建自己的 lunch 目标来替代 `sdk_phone64_x86_64`。

### 65.2.9 构建流程概览

```mermaid
flowchart TD
    A["source build/envsetup.sh"] --> B["lunch product-release-variant"]
    B --> C["m (or make)"]
    C --> D["Soong (Android.bp)"]
    C --> E["Kati (Android.mk)"]
    D --> F["Siso (default) or Ninja"]
    E --> F
    F --> G["Compile C/C++ (clang)"]
    F --> H["Compile Java (javac + d8)"]
    F --> I["Compile AIDL"]
    F --> J["Process resources (aapt2)"]
    G --> K["Link shared libraries"]
    H --> L["Create DEX files"]
    K --> M["Package into partitions"]
    L --> M
    J --> M
    M --> N["system.img"]
    M --> O["vendor.img"]
    M --> P["product.img"]
    M --> Q["boot.img"]
    M --> R["super.img"]

    style A fill:#e1f5fe
    style B fill:#e1f5fe
    style C fill:#fff3e0
    style R fill:#e8f5e9
```

在 Android 17 中，最终构建步骤默认通过 **Siso** 运行，而非传统的 Ninja。`build/soong/ui/build/config.go` 设置了 `NINJA_DEFAULT = NINJA_SISO`，因此 `m` 命令使用 Siso 驱动 Soong 生成的构建图，除非你覆盖它（设置 `SOONG_NINJA=ninja` 可回退到经典 Ninja；macOS CI 构建器也会自动回退）。Siso 与 Soong 输出的 Ninja 清单在线兼容，因此从 ROM 作者的角度来看，构建仍然“感觉像 Ninja”——相同的 `m`，相同的 `out/` 布局——但它增加了更好的远程执行和缓存钩子。本章的所有内容在两个执行器下的表现完全相同。

---
## 65.3 创建设备配置

这是定制 ROM 的核心：设备配置目录。它告诉构建系统要构建什么、如何构建以及每个分区中要包含什么内容。

### 65.3.1 理解 Goldfish 设备树

在创建我们自己的配置之前，让我们先了解现有的模拟器设备树。Goldfish 模拟器配置位于：

```
device/generic/goldfish/
```

其结构为：

```
device/generic/goldfish/
    AndroidProducts.mk              # Lists all product makefiles
    64bitonly/
        product/
            sdk_phone64_x86_64.mk   # Product definition
    board/
        BoardConfigCommon.mk        # Common board configuration
        emu64x/
            BoardConfig.mk          # x86_64-specific board config
            details.mk              # Kernel and fstab setup
    product/
        phone.mk                    # Phone product configuration
        handheld.mk                 # Handheld device base
        base_handheld.mk            # Handheld base with sounds
        generic.mk                  # Vendor/generic config
        versions.mk                 # Shipping API level
    overlay/                        # Static resource overlays
    rro_overlays/                   # Runtime resource overlays
        ConnectivityOverlay/
        RanchuCommonOverlay/
        TetheringOverlay/
    hals/                           # HAL implementations
        audio/
        camera/
        sensors/
        radio/
    sepolicy/                       # SELinux policies
    init/                           # Init scripts
        init.ranchu.rc
```

`sdk_phone64_x86_64` 的产品定义链如下：

```mermaid
graph TD
    A["sdk_phone64_x86_64.mk"] -->|inherits| B["phone.mk"]
    A -->|inherits| C["emu64x/details.mk"]
    B -->|inherits| D["handheld.mk"]
    B -->|inherits| E["base_phone.mk"]
    D -->|inherits| F["base_handheld.mk"]
    D -->|inherits| G["generic_system.mk"]
    D -->|inherits| H["handheld_system_ext.mk"]
    D -->|inherits| I["aosp_product.mk"]
    F -->|inherits| J["handheld_product.mk"]
    F -->|inherits| K["handheld_vendor.mk"]
    F -->|inherits| L["AllAudio.mk"]
    C -->|inherits| M["x86_64.mk kernel"]

    A2["emu64x/BoardConfig.mk"] -->|includes| N["BoardConfigCommon.mk"]
    N -->|includes| O["BoardConfigGsiCommon.mk"]

    style A fill:#fff3e0
    style A2 fill:#e1f5fe
```

让我们检查该链中的关键文件。

**`device/generic/goldfish/AndroidProducts.mk`** —— 列出每个产品 makefile：

```makefile
# device/generic/goldfish/AndroidProducts.mk
PRODUCT_MAKEFILES := \
    $(LOCAL_DIR)/64bitonly/product/sdk_phone64_x86_64.mk \
    $(LOCAL_DIR)/64bitonly/product/sdk_phone64_arm64.mk \
    ...
```

**`device/generic/goldfish/64bitonly/product/sdk_phone64_x86_64.mk`** —— 顶层产品定义：

```makefile
# device/generic/goldfish/64bitonly/product/sdk_phone64_x86_64.mk
PRODUCT_USE_DYNAMIC_PARTITIONS := true
BOARD_EMULATOR_DYNAMIC_PARTITIONS_SIZE ?= $(shell expr 1800 \* 1048576 )
BOARD_SUPER_PARTITION_SIZE := $(shell expr ... + 8388608 )

$(call inherit-product, $(SRC_TARGET_DIR)/product/core_64_bit_only.mk)
$(call inherit-product, device/generic/goldfish/board/emu64x/details.mk)
$(call inherit-product, device/generic/goldfish/product/phone.mk)

PRODUCT_BRAND := Android
PRODUCT_NAME := sdk_phone64_x86_64
PRODUCT_DEVICE := emu64x
PRODUCT_MODEL := Android SDK built for x86_64
```

这四个 `PRODUCT_*` 变量是构建目标的身份标识：

| 变量 | 用途 | 我们的值 |
|----------|---------|-----------|
| `PRODUCT_NAME` | Lunch 目标名称 | `bookphone` |
| `PRODUCT_DEVICE` | 板级/设备名称，对应 `BoardConfig.mk` | `bookdevice` |
| `PRODUCT_BRAND` | 在「设置」中显示的品牌 | `AospBook` |
| `PRODUCT_MODEL` | 在「设置」中显示的型号 | `AospBook Phone` |

**`device/generic/goldfish/board/BoardConfigCommon.mk`** —— 所有 Goldfish 目标共享的硬件级配置：

```makefile
# device/generic/goldfish/board/BoardConfigCommon.mk (key excerpts)
include build/make/target/board/BoardConfigGsiCommon.mk

BOARD_VENDOR_SEPOLICY_DIRS += device/generic/goldfish/sepolicy/vendor
TARGET_BOOTLOADER_BOARD_NAME := goldfish_$(TARGET_ARCH)

BUILD_EMULATOR_OPENGL := true
BUILD_QEMU_IMAGES := true
USE_OPENGL_RENDERER := true

# Emulator doesn't support sparse image format
TARGET_USERIMAGES_SPARSE_EXT_DISABLED := true

# emulator is Non-A/B device
AB_OTA_UPDATER := none

# emulator needs super.img
BOARD_BUILD_SUPER_IMAGE_BY_DEFAULT := true

# 8G + 8M
BOARD_SUPER_PARTITION_SIZE ?= 8598323200
BOARD_SUPER_PARTITION_GROUPS := emulator_dynamic_partitions

BOARD_EMULATOR_DYNAMIC_PARTITIONS_PARTITION_LIST := \
  system \
  system_dlkm \
  system_ext \
  product \
  vendor
```

### 65.3.2 创建我们的设备目录

现在我们创建自己的设备配置。约定格式为 `device/<供应商>/<设备>`：

```bash
# Create the directory structure
mkdir -p device/AospBook/bookphone
```

### 65.3.3 AndroidProducts.mk

该文件将我们的产品注册到构建系统中：

```makefile
# device/AospBook/bookphone/AndroidProducts.mk
#
# This file is read by the build system to discover our product makefiles.
# Each entry in PRODUCT_MAKEFILES becomes a valid lunch target.

PRODUCT_MAKEFILES := \
    $(LOCAL_DIR)/bookphone.mk
```

当构建系统扫描 `device/` 目录时，它会查找 `AndroidProducts.mk` 文件。`PRODUCT_MAKEFILES` 中列出的每个路径都定义了一个 lunch 目标，其名称由该 makefile 中设置的 `PRODUCT_NAME` 决定。

### 65.3.4 产品 Makefile：bookphone.mk

这是顶层产品定义。它从 Goldfish 继承以获取所有模拟器基础设施，然后覆盖我们的自定义内容：

```makefile
# device/AospBook/bookphone/bookphone.mk
#
# Top-level product makefile for AospBook Phone.
# This defines the lunch target "bookphone".
#
# Inherits from the Goldfish emulator to get all emulator-specific
# packages, HALs, kernel configuration, and hardware support.

# ============================================================
# Inherit from Goldfish emulator
# ============================================================

# Use dynamic partitions, same sizing as stock emulator
PRODUCT_USE_DYNAMIC_PARTITIONS := true
BOARD_EMULATOR_DYNAMIC_PARTITIONS_SIZE ?= $(shell expr 2400 \* 1048576)
BOARD_SUPER_PARTITION_SIZE := \
    $(shell expr $(BOARD_EMULATOR_DYNAMIC_PARTITIONS_SIZE) + 8388608)

# 64-bit only configuration
$(call inherit-product, $(SRC_TARGET_DIR)/product/core_64_bit_only.mk)

# Goldfish board details (kernel, fstab, etc.)
$(call inherit-product, device/generic/goldfish/board/emu64x/details.mk)

# Goldfish phone configuration (HALs, permissions, vendor packages)
$(call inherit-product, device/generic/goldfish/product/phone.mk)

# Our device-specific configuration
$(call inherit-product, device/AospBook/bookphone/device.mk)

# ============================================================
# Product identity
# ============================================================
PRODUCT_BRAND := AospBook
PRODUCT_NAME := bookphone
PRODUCT_DEVICE := bookdevice
PRODUCT_MODEL := AospBook Phone
PRODUCT_MANUFACTURER := AospBook

# Build fingerprint (shown in Settings > About phone)
BUILD_FINGERPRINT := AospBook/bookphone/bookdevice:17/BP1A.250505.005/eng.builder:userdebug/dev-keys

# ============================================================
# Additional product properties
# ============================================================
PRODUCT_PROPERTY_OVERRIDES += \
    ro.build.display.id=AospBook-1.0 \
    ro.aospbook.version=1.0.0 \
    ro.aospbook.build.type=development \
    persist.sys.timezone=America/Los_Angeles
```

### 65.3.5 设备 Makefile：device.mk

该文件包含设备特定的软件包、复制文件和属性：

```makefile
# device/AospBook/bookphone/device.mk
#
# Device-level configuration for AospBook Phone.
# This is where we add our custom packages, overlays, and copy files.

# ============================================================
# Custom packages
# ============================================================
PRODUCT_PACKAGES += \
    BookSampleApp \
    BookReader

# Custom system service
PRODUCT_PACKAGES += \
    BookService

# Custom overlays
PRODUCT_PACKAGES += \
    BookFrameworkOverlay \
    BookSystemUIOverlay

# Custom boot animation
PRODUCT_COPY_FILES += \
    device/AospBook/bookphone/bootanimation/bootanimation.zip:$(TARGET_COPY_OUT_PRODUCT)/media/bootanimation.zip

# ============================================================
# Custom properties
# ============================================================
PRODUCT_PRODUCT_PROPERTIES += \
    ro.aospbook.features.dark_mode_default=true \
    ro.aospbook.features.custom_qs=true

# ============================================================
# SELinux policy
# ============================================================
BOARD_VENDOR_SEPOLICY_DIRS += device/AospBook/bookphone/sepolicy/vendor

# ============================================================
# Soong namespace (allows our modules to be found)
# ============================================================
PRODUCT_SOONG_NAMESPACES += device/AospBook/bookphone
```

### 65.3.6 BoardConfig.mk

板级配置定义了硬件级参数。由于我们的目标平台是模拟器，我们从 Goldfish 的板级配置继承：

```makefile
# device/AospBook/bookphone/BoardConfig.mk
#
# Board configuration for AospBook Phone (emulator-based).
# This inherits from the Goldfish x86_64 board and customizes
# partition sizes and SELinux.

# x86_64 emulator architecture
TARGET_CPU_ABI := x86_64
TARGET_ARCH := x86_64
TARGET_ARCH_VARIANT := x86_64
TARGET_2ND_ARCH_VARIANT := x86_64

# Inherit common Goldfish board config
include device/generic/goldfish/board/BoardConfigCommon.mk

# ============================================================
# Partition sizes
# ============================================================
# Increase userdata for development (2 GB)
BOARD_USERDATAIMAGE_PARTITION_SIZE := 2147483648

# ============================================================
# SELinux
# ============================================================
BOARD_VENDOR_SEPOLICY_DIRS += device/AospBook/bookphone/sepolicy/vendor

# ============================================================
# Kernel
# ============================================================
# Use the same prebuilt kernel as Goldfish
# (See Section 65.11 for building a custom kernel)
TARGET_KERNEL_USE ?= 6.12

# ============================================================
# Recovery
# ============================================================
TARGET_NO_RECOVERY := true

# ============================================================
# Verified Boot
# ============================================================
BOARD_AVB_ENABLE := true
```

### 65.3.7 构建系统如何发现我们的产品

当你运行 `lunch bookphone-trunk_staging-userdebug` 时，构建系统会：

```mermaid
sequenceDiagram
    participant User
    participant envsetup.sh
    participant Build System
    participant AndroidProducts.mk
    participant bookphone.mk
    participant BoardConfig.mk

    User->>envsetup.sh: source build/envsetup.sh
    envsetup.sh->>Build System: Scan device/**/AndroidProducts.mk
    Build System->>AndroidProducts.mk: Found device/AospBook/bookphone/AndroidProducts.mk
    AndroidProducts.mk->>Build System: Register bookphone.mk

    User->>envsetup.sh: lunch bookphone-trunk_staging-userdebug
    envsetup.sh->>Build System: Set TARGET_PRODUCT=bookphone
    Build System->>bookphone.mk: Parse product makefile
    bookphone.mk->>Build System: PRODUCT_DEVICE=bookdevice
    Build System->>BoardConfig.mk: Load device/AospBook/bookphone/BoardConfig.mk
    Build System->>Build System: Resolve all inherit-product chains
    Build System->>User: Build environment configured
```

### 65.3.8 验证产品注册

创建这些文件后，验证构建系统是否识别了你的产品：

```bash
# Source the environment
source build/envsetup.sh

# Check that our product appears in the list of registered products
list_products | grep bookphone
# Expected output: bookphone

# Select our target (product-release-variant triple)
lunch bookphone-trunk_staging-userdebug

# Verify the environment
echo "TARGET_PRODUCT=$TARGET_PRODUCT"         # bookphone
echo "TARGET_BUILD_VARIANT=$TARGET_BUILD_VARIANT" # userdebug
echo "TARGET_ARCH=$TARGET_ARCH"               # x86_64
printconfig
```

### 65.3.9 产品变量命名空间

构建系统定义了一组丰富的 `PRODUCT_*` 变量。以下是 ROM 构建中最重要的一些变量：

| 变量 | 用途 | 示例 |
|----------|---------|---------|
| `PRODUCT_NAME` | Lunch 目标名称 | `bookphone` |
| `PRODUCT_DEVICE` | 对应板级配置目录 | `bookdevice` |
| `PRODUCT_BRAND` | 品牌字符串 | `AospBook` |
| `PRODUCT_MODEL` | 型号字符串 | `AospBook Phone` |
| `PRODUCT_MANUFACTURER` | 制造商字符串 | `AospBook` |
| `PRODUCT_PACKAGES` | 要包含在构建中的模块 | `BookSampleApp` |
| `PRODUCT_COPY_FILES` | 要复制到镜像中的文件 | `src:dest` 对 |
| `PRODUCT_PROPERTY_OVERRIDES` | 系统属性（`/system`） | `ro.foo=bar` |
| `PRODUCT_PRODUCT_PROPERTIES` | 产品属性（`/product`） | `ro.foo=bar` |
| `PRODUCT_VENDOR_PROPERTIES` | 供应商属性（`/vendor`） | `ro.foo=bar` |
| `PRODUCT_SOONG_NAMESPACES` | Soong 模块搜索路径 | 目录路径 |
| `PRODUCT_ENFORCE_RRO_TARGETS` | 对目标强制使用 RRO | `framework-res` |
| `PRODUCT_ENFORCE_RRO_EXCLUDED_OVERLAYS` | 排除 RRO 强制 | overlay 路径 |

### 65.3.10 继承机制

`$(call inherit-product, ...)` 函数是产品配置的基石。它的工作原理是将被包含的 makefile 的变量值追加到包含它的 makefile 的变量中：

```makefile
# In parent.mk:
PRODUCT_PACKAGES += ParentApp

# In child.mk:
$(call inherit-product, parent.mk)
PRODUCT_PACKAGES += ChildApp

# Result: PRODUCT_PACKAGES = ParentApp ChildApp
```

这与简单的 `include` 语句不同。`inherit-product` 函数使用一种命名空间机制，以防止多个 makefile 定义相同变量时发生冲突。

还有 `$(call inherit-product-if-exists, ...)`，如果文件不存在则静默成功——这对于可选的供应商覆盖层非常有用。

### 65.3.11 通用系统映像与设备启动

我们的 `bookphone` 产品构建了一个完整的设备映像，但 Android 还附带了一个**通用系统映像（GSI）**：一个单一的 `system.img`，它按照 Treble 接口合约构建，可以在任何符合 Treble 规范的供应商分区之上启动。GSI 是用于对照纯 AOSP 验证新设备供应商实现的合理性检查工具，同时兼容性测试套件（CTS-on-GSI）和供应商测试套件（VTS）也用它来验证供应商/系统分离。

GSI 产品位于 `build/make/target/product/` 目录下：

```bash
lunch aosp_arm64-trunk_staging-userdebug   # arm64 GSI
lunch aosp_x86_64-trunk_staging-userdebug  # x86_64 GSI
```

`build/make/target/product/aosp_arm64.mk` 自述为 "aosp_arm64-userdebug 的系统映像是一个 GSI"，并引入了 `generic_system.mk` 和 `gsi_release.mk`；其板级配置来自 `build/make/target/board/BoardConfigGsiCommon.mk`。Android 17 还提供了 `aosp_arm64_fullmte.mk`，这是一个强制启用 Arm 内存标记扩展（MTE）以进行堆破坏测试的 GSI 变体。

使用 GSI 进行真实设备启动的流程是：

```mermaid
graph TD
    A["Vendor partition (vendor.img) from the OEM"] --> D["Boot a Treble device"]
    B["m aosp_arm64 -> system.img (GSI)"] --> D
    D --> E["fastboot flash system system.img"]
    E --> F["Reboot; AOSP system runs on OEM vendor"]
    F --> G["Run CTS-on-GSI / VTS to validate the split"]

    style B fill:#fff3e0
    style G fill:#e8f5e9
```

刷写 GSI 通常使用 `fastbootd`（用户空间 fastboot），因为 `system` 是一个动态分区：

```bash
fastboot reboot fastboot          # enter fastbootd
fastboot flash system system.img  # the GSI
fastboot -w                        # wipe userdata (required on a different system)
fastboot reboot
```

GSI 是一种调试和合规性工具，不是日常使用的 ROM：它们不包含任何供应商应用，完全依赖设备现有的供应商分区。对于我们的定制 ROM，我们将构建完整的设备映像，但了解 GSI 路径对于将定制 ROM 引入新硬件至关重要。

---
## 65.4 添加自定义应用

### 65.4.1 理解 PRODUCT_PACKAGES

出现在 `PRODUCT_PACKAGES` 中的每个模块都会被构建并包含在相应的分区映像中。模块名称映射到在 `Android.bp`（Soong）或 `Android.mk`（Make）文件中定义的构建规则。

基本系统包定义在 `build/make/target/product/base_system.mk`：

```makefile
# build/make/target/product/base_system.mk (excerpt)
PRODUCT_PACKAGES += \
    abx \
    am \
    app_process \
    atrace \
    bootanimation \
    bootstat \
    bugreport \
    cmd \
    ...
```

这些是功能性 Android 系统的最小包。我们的产品通过 Goldfish 手机配置链继承它们。

### 65.4.2 添加预构建 APK

假设你有一个第三方 APK（例如，PDF 阅读器）想要包含在你的 ROM 中。创建一个预构建模块：

```
device/AospBook/bookphone/apps/prebuilt/BookReader/
    Android.bp
    BookReader.apk
```

`Android.bp` 文件定义了一个预构建应用：

```json
// device/AospBook/bookphone/apps/prebuilt/BookReader/Android.bp
//
// Prebuilt APK for BookReader PDF viewer.
// This is included in the system image via PRODUCT_PACKAGES += BookReader.

android_app_import {
    name: "BookReader",

    // The APK file in this directory
    apk: "BookReader.apk",

    // Install to the /product partition (not /system)
    product_specific: true,

    // Allow the app to be updated from the Play Store
    overrides: [],

    // Signature: presigned means keep the APK's existing signature
    presigned: true,

    // Optional: mark as privileged if it needs privileged permissions
    // privileged: true,

    // Optimize DEX code during build
    dex_preopt: {
        enabled: true,
    },
}
```

关键 `android_app_import` 属性：

| 属性 | 值 | 描述 |
|------|------|------|
| `apk` | 文件名 | APK 文件的路径 |
| `presigned` | `true`/`false` | 保留现有签名 vs. 重新签名 |
| `certificate` | `"platform"`、`"shared"`、`"media"`、路径 | 签名密钥 |
| `privileged` | `true`/`false` | 安装到 `priv-app/` |
| `product_specific` | `true`/`false` | 安装到 `/product` 分区 |
| `vendor` | `true`/`false` | 安装到 `/vendor` 分区 |
| `dex_preopt.enabled` | `true`/`false` | 在构建时预优化 DEX |

如果你的 APK 尚未使用正确的密钥签名，请使用 `certificate` 替代 `presigned`：

```json
android_app_import {
    name: "BookReader",
    apk: "BookReader.apk",
    product_specific: true,
    certificate: "platform",   // Re-sign with the platform key
    dex_preopt: {
        enabled: true,
    },
}
```

签名密钥名称映射到 `build/make/target/product/security/` 中的文件：

| 密钥名称 | 文件 | 用途 |
|----------|------|------|
| `platform` | `platform.pk8`、`platform.x509.pem` | 具有 `android:sharedUserId="android.uid.system"` 的系统应用 |
| `shared` | `shared.pk8`、`shared.x509.pem` | 共享数据的应用（联系人、电话） |
| `media` | `media.pk8`、`media.x509.pem` | 媒体/下载系统应用 |
| `testkey` | `testkey.pk8`、`testkey.x509.pem` | 默认开发签名密钥 |

### 65.4.3 将自定义应用构建到映像中

现在让我们从源代码创建一个自定义应用。该应用将作为 AOSP 构建的一部分进行构建、编译、签名并被放置到系统映像中。

创建应用目录：

```
device/AospBook/bookphone/apps/BookSampleApp/
    Android.bp
    AndroidManifest.xml
    res/
        layout/
            activity_main.xml
        values/
            strings.xml
        mipmap-xxxhdpi/
            ic_launcher.png
    src/
        com/
            aospbook/
                sample/
                    MainActivity.java
```

**Android.bp** —— Soong 构建定义：

```json
// device/AospBook/bookphone/apps/BookSampleApp/Android.bp
//
// Custom sample app built from source, included in the system image.

android_app {
    name: "BookSampleApp",

    // Source files
    srcs: ["src/**/*.java"],

    // Android SDK version to compile against
    sdk_version: "current",

    // Install to the /product partition
    product_specific: true,

    // Sign with the platform key
    certificate: "platform",

    // Resource directories
    resource_dirs: ["res"],

    // Static library dependencies
    static_libs: [
        "androidx.appcompat_appcompat",
        "com.google.android.material_material",
    ],

    // Optimize DEX code
    optimize: {
        enabled: true,
        shrink: true,
        optimize: true,
        proguard_flags_files: ["proguard-rules.pro"],
    },

    // DEX preoptimization
    dex_preopt: {
        enabled: true,
    },
}
```

**AndroidManifest.xml**：

```xml
<?xml version="1.0" encoding="utf-8"?>
<!-- device/AospBook/bookphone/apps/BookSampleApp/AndroidManifest.xml -->
<manifest xmlns:android="http://schemas.android.com/apk/res/android"
    package="com.aospbook.sample">

    <application
        android:label="@string/app_name"
        android:icon="@mipmap/ic_launcher"
        android:theme="@style/Theme.AppCompat.DayNight">

        <activity
            android:name=".MainActivity"
            android:exported="true">
            <intent-filter>
                <action android:name="android.intent.action.MAIN" />
                <category android:name="android.intent.category.LAUNCHER" />
            </intent-filter>
        </activity>
    </application>

</manifest>
```

**MainActivity.java**：

```java
// device/AospBook/bookphone/apps/BookSampleApp/src/com/aospbook/sample/MainActivity.java
package com.aospbook.sample;

import android.app.Activity;
import android.os.Build;
import android.os.Bundle;
import android.widget.TextView;

/**
 * Sample app demonstrating a custom app built into an AOSP-based ROM.
 *
 * This activity displays system information to verify that the custom
 * ROM is running correctly.
 */
public class MainActivity extends Activity {

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        TextView textView = new TextView(this);
        textView.setPadding(32, 32, 32, 32);
        textView.setTextSize(18);
        textView.setText(buildInfoString());
        setContentView(textView);
    }

    private String buildInfoString() {
        StringBuilder sb = new StringBuilder();
        sb.append("AospBook ROM Info\n");
        sb.append("=================\n\n");
        sb.append("Brand: ").append(Build.BRAND).append("\n");
        sb.append("Model: ").append(Build.MODEL).append("\n");
        sb.append("Device: ").append(Build.DEVICE).append("\n");
        sb.append("Product: ").append(Build.PRODUCT).append("\n");
        sb.append("Build ID: ").append(Build.DISPLAY).append("\n");
        sb.append("Android Version: ").append(Build.VERSION.RELEASE).append("\n");
        sb.append("SDK Level: ").append(Build.VERSION.SDK_INT).append("\n");
        sb.append("Build Type: ").append(Build.TYPE).append("\n");
        sb.append("Fingerprint: ").append(Build.FINGERPRINT).append("\n");

        // Check for our custom property
        String romVersion = System.getProperty("ro.aospbook.version", "unknown");
        sb.append("\nROM Version: ").append(romVersion).append("\n");

        return sb.toString();
    }
}
```

**res/values/strings.xml**：

```xml
<?xml version="1.0" encoding="utf-8"?>
<resources>
    <string name="app_name">AospBook Sample</string>
</resources>
```

**res/layout/activity_main.xml**：

```xml
<?xml version="1.0" encoding="utf-8"?>
<LinearLayout
    xmlns:android="http://schemas.android.com/apk/res/android"
    android:layout_width="match_parent"
    android:layout_height="match_parent"
    android:orientation="vertical"
    android:padding="16dp">

    <TextView
        android:id="@+id/info_text"
        android:layout_width="match_parent"
        android:layout_height="wrap_content"
        android:textSize="16sp"
        android:fontFamily="monospace" />

</LinearLayout>
```

### 65.4.4 移除默认应用

要移除你不想要的默认 AOSP 应用，请使用 `PRODUCT_PACKAGES_REMOVE`：

```makefile
# In device.mk
PRODUCT_PACKAGES_REMOVE += \
    Browser2 \
    Calendar \
    DeskClock \
    Gallery2 \
    Music
```

这将从父 makefile 继承的集合中移除这些应用。这些应用仍然会被构建（它们可能是其他模块的依赖项），但不会安装到映像中。

或者，你可以通过不继承某些 makefile 来排除整个 AOSP 应用类别。例如，如果你不想要电话应用：

```makefile
# Instead of inheriting full_base_telephony.mk, inherit full_base.mk
$(call inherit-product, $(SRC_TARGET_DIR)/product/full_base.mk)
```

### 65.4.5 特权应用和权限

安装到 `/system/priv-app/` 或 `/product/priv-app/` 的应用可以请求普通应用不可用的特权权限。要使应用成为特权应用：

```json
// In Android.bp
android_app {
    name: "BookPrivilegedApp",
    privileged: true,
    product_specific: true,
    certificate: "platform",
    // ...
}
```

特权应用需要一个权限许可列表。创建：

```xml
<!-- device/AospBook/bookphone/permissions/privapp-permissions-bookphone.xml -->
<?xml version="1.0" encoding="utf-8"?>
<permissions>
    <privapp-permissions package="com.aospbook.privileged">
        <permission name="android.permission.MANAGE_USERS" />
        <permission name="android.permission.INTERACT_ACROSS_USERS" />
    </privapp-permissions>
</permissions>
```

并将其复制到映像中：

```makefile
# In device.mk
PRODUCT_COPY_FILES += \
    device/AospBook/bookphone/permissions/privapp-permissions-bookphone.xml:$(TARGET_COPY_OUT_PRODUCT)/etc/permissions/privapp-permissions-bookphone.xml
```

### 65.4.6 应用安装位置

```mermaid
graph TD
    subgraph "Partition Layout"
        A["/system/app/"] -->|Regular system apps| A1["Settings, SystemUI, ..."]
        B["/system/priv-app/"] -->|Privileged system apps| B1["Phone, Contacts, ..."]
        C["/product/app/"] -->|Product apps| C1["Custom regular apps"]
        D["/product/priv-app/"] -->|Product privileged| D1["Custom privileged apps"]
        E["/vendor/app/"] -->|Vendor apps| E1["Hardware-specific apps"]
        F["/data/app/"] -->|User-installed apps| F1["Play Store downloads"]
    end

    style C fill:#fff3e0
    style D fill:#fff3e0
```

构建系统将模块属性映射到安装路径：

| `Android.bp` 属性 | 安装路径 |
|-------------------|----------|
| （无 — 默认） | `/system/app/<name>/` |
| `privileged: true` | `/system/priv-app/<name>/` |
| `product_specific: true` | `/product/app/<name>/` |
| `product_specific: true` + `privileged: true` | `/product/priv-app/<name>/` |
| `vendor: true` | `/vendor/app/<name>/` |
| `system_ext_specific: true` | `/system_ext/app/<name>/` |

---
## 65.5 修改框架行为

### 65.5.1 运行时资源覆盖（Runtime Resource Overlay, RRO）

运行时资源覆盖（RRO）是推荐的自定义框架行为方式，无需修改框架源代码。RRO 是一个小型 APK，仅包含覆盖目标包中默认值的资源。

框架的可配置行为定义在：

```
frameworks/base/core/res/res/values/config.xml
```

该文件（7759 行）包含数百个配置值。RRO 可以覆盖其中任意一个。

**RRO 的工作原理：**

```mermaid
sequenceDiagram
    participant PMS as PackageManagerService
    participant OMS as OverlayManagerService
    participant RRO as RRO APK
    participant Target as Target Package (e.g., framework-res)
    participant App as Application

    PMS->>OMS: Register overlay APK
    OMS->>RRO: Parse AndroidManifest.xml
    OMS->>OMS: Match targetPackage to installed package
    OMS->>OMS: Enable overlay (if static or user-enabled)

    App->>Target: getResources().getBoolean(R.bool.config_foo)
    Target->>OMS: Check for overlaid value
    OMS->>RRO: Read overlaid resource
    RRO-->>App: Return overridden value
```

**创建框架 RRO：**

创建覆盖目录结构：

```
device/AospBook/bookphone/overlay/BookFrameworkOverlay/
    Android.bp
    AndroidManifest.xml
    res/
        values/
            config.xml
            bools.xml
```

**Android.bp：**

```json
// device/AospBook/bookphone/overlay/BookFrameworkOverlay/Android.bp
//
// Runtime Resource Overlay for the framework (android package).
// Overrides default configuration values.

runtime_resource_overlay {
    name: "BookFrameworkOverlay",

    // The target package this overlay applies to
    // "android" is the framework-res package
    sdk_version: "current",

    // Install to the product partition
    product_specific: true,
}
```

**AndroidManifest.xml：**

```xml
<!-- device/AospBook/bookphone/overlay/BookFrameworkOverlay/AndroidManifest.xml -->
<manifest xmlns:android="http://schemas.android.com/apk/res/android"
    package="com.aospbook.overlay.framework">

    <application android:hasCode="false" />

    <overlay
        android:targetPackage="android"
        android:isStatic="true"
        android:priority="10"
        />
</manifest>
```

关键的清单属性：

| 属性（Attribute） | 值（Value） | 含义（Meaning） |
|-------------------|-------------|------------------|
| `targetPackage`   | `"android"` | 覆盖目标为框架 |
| `isStatic`        | `"true"`    | 始终启用，用户无法禁用 |
| `priority`        | `"10"`      | 存在多个覆盖时，优先级高的生效 |

**res/values/config.xml** —— 覆盖框架默认值：

```xml
<?xml version="1.0" encoding="utf-8"?>
<!-- Override framework configuration values -->
<resources>
    <!-- Enable dark mode by default -->
    <integer name="config_defaultNightMode">2</integer>
    <!-- 0=MODE_NIGHT_NO, 1=MODE_NIGHT_YES, 2=MODE_NIGHT_AUTO -->

    <!-- Default wallpaper component -->
    <string name="default_wallpaper_component" translatable="false">
        com.aospbook.wallpaper/.DefaultWallpaperService
    </string>

    <!-- Enable always-on display by default -->
    <bool name="config_dozeAlwaysOnDisplayAvailable">true</bool>

    <!-- Screen brightness settings -->
    <integer name="config_screenBrightnessSettingDefault">128</integer>
    <integer name="config_screenBrightnessSettingMinimum">10</integer>

    <!-- Lock screen: allow rotation -->
    <bool name="config_enableLockScreenRotation">true</bool>

    <!-- Power button behavior: long press = power menu -->
    <integer name="config_longPressOnPowerBehavior">1</integer>

    <!-- Show battery percentage in status bar by default -->
    <bool name="config_defaultBatteryPercentageSetting">true</bool>

    <!-- Haptic feedback default -->
    <bool name="config_enableHapticTextHandle">true</bool>
</resources>
```

要查看所有可覆盖的框架配置值，请检查：

```
frameworks/base/core/res/res/values/config.xml
```

自定义 ROM 中一些常用的覆盖值：

| 资源（Resource） | 类型（Type） | 默认值（Default） | 描述（Description） |
|------------------|--------------|-------------------|----------------------|
| `config_defaultNightMode` | integer | 0 | 默认界面模式（深色/浅色） |
| `config_longPressOnPowerBehavior` | integer | 1 | 电源键长按行为 |
| `config_dozeAlwaysOnDisplayAvailable` | bool | false | 始终显示（Always-on display） |
| `config_enableLockScreenRotation` | bool | false | 锁屏旋转 |
| `config_screenBrightnessSettingDefault` | integer | 因设备而异 | 默认亮度 |
| `config_defaultBatteryPercentageSetting` | bool | false | 状态栏电池百分比 |
| `config_enableHapticTextHandle` | bool | false | 文本选择触感反馈 |

### 65.5.2 验证 RRO 安装

构建完成后，您可以验证您的覆盖是否生效：

```bash
# On the running device/emulator:
adb shell cmd overlay list
# Expected output includes:
# com.aospbook.overlay.framework
#     [x] com.aospbook.overlay.framework (targeting android, priority 10)

# Check a specific overlaid value:
adb shell cmd overlay dump com.aospbook.overlay.framework

# Or query the resource directly:
adb shell settings get system screen_brightness
```

### 65.5.3 修改框架源代码

对于无法通过 RRO 实现的更改，您必须直接修改框架源代码。这是最侵入性的自定义方式，需要谨慎管理（尤其是在基于新 AOSP 版本进行 rebase 时）。

**示例：向设置中添加自定义系统属性**

假设我们想在设置应用中显示我们的 ROM 版本。关于手机屏幕从 `android.os.Build` 读取构建属性。

Build 类定义在：

```
frameworks/base/core/java/android/os/Build.java
```

我们可以添加一个新字段：

```java
// Add to frameworks/base/core/java/android/os/Build.java
// (inside the class body)

/**
 * The custom ROM version, as set by the ROM builder.
 * Read from the system property "ro.aospbook.version".
 */
public static final String AOSPBOOK_VERSION =
    SystemProperties.get("ro.aospbook.version", "unknown");
```

该属性由我们的产品配置设置：

```makefile
# In device.mk or bookphone.mk
PRODUCT_PROPERTY_OVERRIDES += ro.aospbook.version=1.0.0
```

### 65.5.4 添加新的系统服务

系统服务在 `system_server` 进程中运行，并通过 Binder IPC 提供 API 供应用调用。这是最强大的框架自定义形式。

**系统服务架构：**

```mermaid
graph TD
    subgraph "App Process"
        A[BookManager] -->|Binder proxy| B[IBookService.Stub.Proxy]
    end

    subgraph "system_server Process"
        C[BookService] -->|extends| D[IBookService.Stub]
        D -->|registered with| E[ServiceManager]
    end

    B -.->|Binder IPC| D

    subgraph "Build Artifacts"
        F[IBookService.aidl] -->|aidl compiler| G[IBookService.java]
        G --> B
        G --> D
    end

    style A fill:#e1f5fe
    style C fill:#e8f5e9
    style F fill:#fff3e0
```

**步骤 1：定义 AIDL 接口**

创建目录结构：

```
device/AospBook/bookphone/services/BookService/
    Android.bp
    aidl/
        com/aospbook/service/
            IBookService.aidl
    src/
        com/aospbook/service/
            BookService.java
            BookServiceManager.java
```

**IBookService.aidl：**

```java
// device/AospBook/bookphone/services/BookService/aidl/com/aospbook/service/IBookService.aidl
package com.aospbook.service;

/**
 * System service interface for AospBook-specific functionality.
 * This service runs in system_server and provides ROM-specific
 * APIs to applications.
 */
interface IBookService {
    /**
     * Returns the current ROM version string.
     */
    String getRomVersion();

    /**
     * Returns the ROM build timestamp (epoch seconds).
     */
    long getBuildTimestamp();

    /**
     * Sets a custom user preference stored in the service.
     * @param key Preference key
     * @param value Preference value
     */
    void setPreference(String key, String value);

    /**
     * Gets a custom user preference.
     * @param key Preference key
     * @return The stored value, or null if not set
     */
    String getPreference(String key);

    /**
     * Returns a list of enabled AospBook features.
     */
    List<String> getEnabledFeatures();
}
```

**步骤 2：实现服务**

**BookService.java：**

```java
// device/AospBook/bookphone/services/BookService/src/com/aospbook/service/BookService.java
package com.aospbook.service;

import android.content.Context;
import android.os.RemoteException;
import android.os.SystemProperties;
import android.util.Log;

import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;

/**
 * System service implementation for AospBook ROM.
 *
 * This service is registered with ServiceManager under the name
 * "aospbook" and can be accessed by apps via BookServiceManager.
 *
 * Registration happens in SystemServer.java during the
 * startOtherServices() phase.
 */
public class BookService extends IBookService.Stub {
    private static final String TAG = "BookService";
    private static final String SERVICE_NAME = "aospbook";

    private final Context mContext;
    private final Map<String, String> mPreferences;

    public BookService(Context context) {
        mContext = context;
        mPreferences = new HashMap<>();
        Log.i(TAG, "BookService initialized");
    }

    @Override
    public String getRomVersion() throws RemoteException {
        return SystemProperties.get("ro.aospbook.version", "unknown");
    }

    @Override
    public long getBuildTimestamp() throws RemoteException {
        String timestamp = SystemProperties.get("ro.build.date.utc", "0");
        try {
            return Long.parseLong(timestamp);
        } catch (NumberFormatException e) {
            return 0;
        }
    }

    @Override
    public void setPreference(String key, String value) throws RemoteException {
        // In a production implementation, this would persist to disk
        // and enforce permission checks.
        enforceCallerPermission();
        synchronized (mPreferences) {
            mPreferences.put(key, value);
        }
        Log.d(TAG, "Preference set: " + key + " = " + value);
    }

    @Override
    public String getPreference(String key) throws RemoteException {
        synchronized (mPreferences) {
            return mPreferences.get(key);
        }
    }

    @Override
    public List<String> getEnabledFeatures() throws RemoteException {
        List<String> features = new ArrayList<>();

        if (SystemProperties.getBoolean(
                "ro.aospbook.features.dark_mode_default", false)) {
            features.add("dark_mode_default");
        }
        if (SystemProperties.getBoolean(
                "ro.aospbook.features.custom_qs", false)) {
            features.add("custom_qs");
        }

        return features;
    }

    /**
     * Returns the service name for ServiceManager registration.
     */
    public static String getServiceName() {
        return SERVICE_NAME;
    }

    private void enforceCallerPermission() {
        // In production, check a custom permission here:
        // mContext.enforceCallingOrSelfPermission(
        //     "com.aospbook.permission.MANAGE_PREFERENCES",
        //     "BookService");
    }
}
```

**步骤 3：Android.bp**

```json
// device/AospBook/bookphone/services/BookService/Android.bp

// AIDL interface library
java_library {
    name: "aospbook-service-aidl",
    srcs: ["aidl/**/*.aidl"],
    sdk_version: "system_current",
    product_specific: true,
}

// Service implementation (runs in system_server)
java_library {
    name: "BookService",
    srcs: ["src/**/*.java"],
    static_libs: [
        "aospbook-service-aidl",
    ],
    libs: [
        "framework",
        "services.core",
    ],
    product_specific: true,
}
```

**步骤 4：在 SystemServer 中注册服务**

`SystemServer`（位于 `frameworks/base/services/java/com/android/server/SystemServer.java`）是所有系统服务启动的地方。要添加我们的服务，我们修改 `startOtherServices()` 方法：

```java
// In frameworks/base/services/java/com/android/server/SystemServer.java
// Add to the startOtherServices() method, near the end:

// AospBook custom service
traceBeginAndSlog("StartBookService");
try {
    ServiceManager.addService("aospbook",
        new com.aospbook.service.BookService(mSystemContext));
} catch (Throwable e) {
    reportWtf("starting BookService", e);
}
traceEnd();
```

或者，使用侵入性较小的方式，您可以创建一个 `SystemService` 子类，并通过 `SystemServiceManager` 注册它：

```java
// Alternative: device/AospBook/bookphone/services/BookService/src/.../BookSystemService.java
package com.aospbook.service;

import android.content.Context;
import android.os.ServiceManager;

import com.android.server.SystemService;

/**
 * SystemService wrapper for BookService.
 * This approach uses the SystemServiceManager lifecycle.
 */
public class BookSystemService extends SystemService {
    private BookService mService;

    public BookSystemService(Context context) {
        super(context);
    }

    @Override
    public void onStart() {
        mService = new BookService(getContext());
        ServiceManager.addService(BookService.getServiceName(), mService);
    }

    @Override
    public void onBootPhase(int phase) {
        if (phase == PHASE_SYSTEM_SERVICES_READY) {
            // Perform initialization that requires other services
        }
    }
}
```

**步骤 5：创建客户端管理类**

应用使用管理类与服务交互：

```java
// device/AospBook/bookphone/services/BookService/src/com/aospbook/service/BookServiceManager.java
package com.aospbook.service;

import android.os.IBinder;
import android.os.RemoteException;
import android.os.ServiceManager;
import android.util.Log;

import java.util.Collections;
import java.util.List;

/**
 * Client-side manager for the AospBook system service.
 *
 * Usage:
 *     BookServiceManager manager = BookServiceManager.getInstance();
 *     String version = manager.getRomVersion();
 */
public class BookServiceManager {
    private static final String TAG = "BookServiceManager";
    private static volatile BookServiceManager sInstance;

    private final IBookService mService;

    private BookServiceManager(IBookService service) {
        mService = service;
    }

    /**
     * Gets the singleton instance of BookServiceManager.
     * Returns null if the service is not available (e.g., on non-AospBook ROMs).
     */
    public static BookServiceManager getInstance() {
        if (sInstance == null) {
            synchronized (BookServiceManager.class) {
                if (sInstance == null) {
                    IBinder binder = ServiceManager.getService("aospbook");
                    if (binder != null) {
                        IBookService service =
                            IBookService.Stub.asInterface(binder);
                        sInstance = new BookServiceManager(service);
                    }
                }
            }
        }
        return sInstance;
    }

    public String getRomVersion() {
        try {
            return mService.getRomVersion();
        } catch (RemoteException e) {
            Log.e(TAG, "Failed to get ROM version", e);
            return "unknown";
        }
    }

    public long getBuildTimestamp() {
        try {
            return mService.getBuildTimestamp();
        } catch (RemoteException e) {
            Log.e(TAG, "Failed to get build timestamp", e);
            return 0;
        }
    }

    public void setPreference(String key, String value) {
        try {
            mService.setPreference(key, value);
        } catch (RemoteException e) {
            Log.e(TAG, "Failed to set preference", e);
        }
    }

    public String getPreference(String key) {
        try {
            return mService.getPreference(key);
        } catch (RemoteException e) {
            Log.e(TAG, "Failed to get preference", e);
            return null;
        }
    }

    public List<String> getEnabledFeatures() {
        try {
            return mService.getEnabledFeatures();
        } catch (RemoteException e) {
            Log.e(TAG, "Failed to get enabled features", e);
            return Collections.emptyList();
        }
    }
}
```

### 65.5.5 自定义服务的 SELinux 策略

任何新的系统服务都需要 SELinux 策略。否则，SELinux（在所有现代 Android 构建中都是强制模式）将阻止该服务运行。

创建策略文件：

```
# device/AospBook/bookphone/sepolicy/vendor/bookservice.te

# Define the BookService type
type bookservice, domain;
type bookservice_exec, exec_type, file_type, system_file_type;

# Allow system_server to register and access the service
allow system_server bookservice_service:service_manager { add find };

# Allow apps to find the service
allow untrusted_app bookservice_service:service_manager find;
allow platform_app bookservice_service:service_manager find;

# Allow the service to read system properties
allow bookservice system_prop:file { read open getattr };
get_prop(bookservice, system_prop)
```

并在 `service_contexts` 中注册服务：

```
# device/AospBook/bookphone/sepolicy/vendor/service_contexts
aospbook                            u:object_r:bookservice_service:s0
```

在 `service.te` 中定义服务类型：

```
# device/AospBook/bookphone/sepolicy/vendor/service.te
type bookservice_service, service_manager_type;
```

添加文件上下文（file contexts）：

```
# device/AospBook/bookphone/sepolicy/vendor/file_contexts
/product/lib/BookService\.jar                u:object_r:system_file:s0
```

### 65.5.6 系统服务生命周期

了解您的服务相对于其他服务的启动顺序很重要：

```mermaid
graph TD
    A["system_server starts"] --> B["Phase: PHASE_WAIT_FOR_DEFAULT_DISPLAY"]
    B --> C["Phase: PHASE_LOCK_SETTINGS_READY"]
    C --> D["Phase: PHASE_SYSTEM_SERVICES_READY"]
    D --> E["Phase: PHASE_DEVICE_SPECIFIC_SERVICES_READY"]
    E --> F["Phase: PHASE_ACTIVITY_MANAGER_READY"]
    F --> G["Phase: PHASE_THIRD_PARTY_APPS_CAN_START"]
    G --> H["Phase: PHASE_BOOT_COMPLETED"]

    D -.->|"Our service starts here"| D

    style D fill:#fff3e0
    style H fill:#e8f5e9
```

---
## 65.6 自定义开机动画

### 65.6.1 开机动画格式

开机动画存储为 ZIP 文件，位于以下位置之一（按顺序检查）：

1. `/system/media/bootanimation.zip`
2. `/product/media/bootanimation.zip`
3. `/oem/media/bootanimation.zip`

格式定义详见 `frameworks/base/cmds/bootanimation/FORMAT.md`。

ZIP 包含：

```
bootanimation.zip (store compression, no deflate)
    desc.txt          # Animation descriptor
    part0/            # First animation part (frames)
        00000.png
        00001.png
        ...
    part1/            # Second animation part
        00000.png
        00001.png
        ...
    audio.wav         # Optional audio (per-part)
```

### 65.6.2 desc.txt 文件

第一行定义全局参数：

```
WIDTH HEIGHT FPS [PROGRESS]
```

后续行定义动画部分：

```
TYPE COUNT PAUSE PATH [FADE [#RGBHEX [CLOCK1 [CLOCK2]]]]
```

**类型值：**

| 类型 | 行为 |
|------|------|
| `p` | 播放直到启动完成，然后停止 |
| `c` | 不管启动状态，播放到完成 |
| `f` | 类似 `p`，但中断时淡出 |

**示例 desc.txt：**

```
1080 1920 30
c 1 0 part0
p 0 0 part1
```

这定义了：

- 1080x1920 分辨率，30 FPS
- `part0`：播放一次直到完成（`c 1`），无暂停
- `part1`：循环播放（`p 0`）直到启动完成

### 65.6.3 创建自定义开机动画

我们来为 AospBook ROM 创建一个简单但专业的开机动画。

**步骤 1：创建帧图像**

你可以使用任何图像编辑器（GIMP、Photoshop、Inkscape）创建帧，或以编程方式生成。每帧必须是 PNG 格式，分辨率与 `desc.txt` 中指定的一致。

```bash
# Create the directory structure
mkdir -p device/AospBook/bookphone/bootanimation/part0
mkdir -p device/AospBook/bookphone/bootanimation/part1

# Example: Generate simple gradient frames using ImageMagick
# Part 0: Fade in the logo (30 frames = 1 second at 30fps)
for i in $(seq -w 0 29); do
    opacity=$(echo "scale=2; $i / 29 * 100" | bc)
    convert -size 1080x1920 xc:black \
        -fill white -gravity center \
        -pointsize 72 -annotate 0 "AospBook" \
        -channel A -evaluate set "${opacity}%" \
        "device/AospBook/bookphone/bootanimation/part0/${i}.png"
done

# Part 1: Pulsing dots (looping animation, 60 frames = 2 seconds)
for i in $(seq -w 0 59); do
    phase=$(echo "scale=4; $i / 60 * 3.14159 * 2" | bc)
    # ... generate frame with animated dots
    convert -size 1080x1920 xc:black \
        -fill white -gravity center \
        -pointsize 48 -annotate 0 "AospBook" \
        "device/AospBook/bookphone/bootanimation/part1/${i}.png"
done
```

**步骤 2：编写 desc.txt**

```
# device/AospBook/bookphone/bootanimation/desc.txt
1080 1920 30
c 1 10 part0
p 0 0 part1
```

说明：

- `1080 1920 30` —— 1080x1920，30 FPS
- `c 1 10 part0` —— 播放 part0 一次直到完成，暂停 10 帧（0.33 秒）
- `p 0 0 part1` —— 循环播放 part1 直到启动完成，循环之间无暂停

**步骤 3：打包动画**

ZIP 必须使用**存储**压缩（无压缩），因为 PNG 文件已经压缩过：

```bash
cd device/AospBook/bookphone/bootanimation

# Create the ZIP with store (no compression)
zip -0qry -i \*.txt \*.png \*.wav @ bootanimation.zip *.txt part*

# Verify the contents
unzip -l bootanimation.zip
```

`-0` 标志至关重要。如果使用默认压缩，开机动画播放器将无法高效读取帧，会导致卡顿或失败。

**步骤 4：包含到构建中**

在 `device.mk` 中：

```makefile
PRODUCT_COPY_FILES += \
    device/AospBook/bookphone/bootanimation/bootanimation.zip:$(TARGET_COPY_OUT_PRODUCT)/media/bootanimation.zip
```

### 65.6.4 测试开机动画

无需完整重建即可测试开机动画：

```bash
# Push directly to a running emulator
adb root
adb remount
adb push bootanimation.zip /product/media/bootanimation.zip

# Restart the boot animation service
adb shell setprop service.bootanim.exit 0
adb shell start bootanim

# Watch it play, then stop:
adb shell setprop service.bootanim.exit 1
```

### 65.6.5 带声音的开机动画

每个部分目录可以包含一个 `audio.wav` 文件，在该部分开始时播放：

```
bootanimation.zip
    desc.txt
    part0/
        audio.wav       # Plays when part0 starts
        00000.png
        ...
    part1/
        00000.png
        ...
```

WAV 文件必须满足：

- PCM 格式（未压缩）
- 16 位或 24 位
- 任意采样率（推荐 44100 Hz）
- 单声道或立体声

### 65.6.6 动态着色

Android 12+ 支持开机动画的动态着色。在 `desc.txt` 的分辨率行之后添加一个特殊行：

```
1080 1920 30
dynamic_colors part1 #1A73E8 #34A853 #FBBC04 #EA4335
c 1 10 part0
p 0 0 part1
```

这告诉动画播放器将 `part1` 帧的 R、G、B、A 通道视为四个动态颜色的蒙版。最终颜色从以下系统属性中读取：

- `persist.bootanim.color1`
- `persist.bootanim.color2`
- `persist.bootanim.color3`
- `persist.bootanim.color4`

### 65.6.7 开机动画源代码

开机动画播放器实现位于：

```
frameworks/base/cmds/bootanimation/
    BootAnimation.cpp          # Main animation player
    BootAnimation.h
    BootAnimationUtil.cpp      # Utility functions
    bootanimation_main.cpp     # Entry point
    audioplay.cpp              # Audio playback
    bootanim.rc                # init service definition
```

`bootanim.rc` 文件定义了 init 服务：

```
# frameworks/base/cmds/bootanimation/bootanim.rc
service bootanim /system/bin/bootanimation
    class core animation
    user graphics
    group graphics audio
    disabled
    oneshot
```

---
## 65.7 定制 SystemUI

SystemUI 是面向用户的层级，负责绘制状态栏、通知面板、快速设置、锁屏以及导航栏。对其进行定制是自定义 ROM 中最显眼的变化之一。

源码位于：

```
frameworks/base/packages/SystemUI/
```

### 65.7.1 SystemUI 架构概述

```mermaid
graph TD
    subgraph "SystemUI Process"
        A[SystemUIApplication] --> B[StatusBar]
        A --> C[NavigationBar]
        A --> D[NotificationShade]
        A --> E[QuickSettings]
        A --> F[LockScreen]
        A --> G[VolumeDialog]
        A --> H[PowerMenu]
        A --> I[Recents]
    end

    subgraph "Key Source Directories"
        B --> B1["statusbar/"]
        C --> C1["navigationbar/"]
        D --> D1["shade/"]
        E --> E1["qs/"]
        F --> F1["keyguard/"]
    end
```

### 65.7.2 通过 RRO 进行定制（非侵入式）

定制 SystemUI 最简单的方式是通过运行时资源覆盖（Runtime Resource Overlay，RRO）。SystemUI 在其自身的 `config.xml` 中暴露出许多配置值：

```
frameworks/base/packages/SystemUI/res/values/config.xml
```

创建一个 SystemUI 覆盖层：

```
device/AospBook/bookphone/overlay/BookSystemUIOverlay/
    Android.bp
    AndroidManifest.xml
    res/
        values/
            config.xml
            dimens.xml
            colors.xml
```

**Android.bp**：

```json
// device/AospBook/bookphone/overlay/BookSystemUIOverlay/Android.bp

runtime_resource_overlay {
    name: "BookSystemUIOverlay",
    sdk_version: "current",
    product_specific: true,
}
```

**AndroidManifest.xml**：

```xml
<manifest xmlns:android="http://schemas.android.com/apk/res/android"
    package="com.aospbook.overlay.systemui">

    <application android:hasCode="false" />

    <overlay
        android:targetPackage="com.android.systemui"
        android:isStatic="true"
        android:priority="10"
        />
</manifest>
```

**res/values/config.xml** —— SystemUI 配置覆盖：

```xml
<?xml version="1.0" encoding="utf-8"?>
<resources>
    <!-- Quick Settings: number of columns -->
    <integer name="quick_settings_num_columns">4</integer>

    <!-- Quick Settings: maximum number of rows -->
    <integer name="quick_settings_max_rows">3</integer>

    <!-- Quick QS Panel: max tiles shown when collapsed -->
    <integer name="quick_qs_panel_max_tiles">6</integer>

    <!-- Quick QS Panel: max rows when collapsed -->
    <integer name="quick_qs_panel_max_rows">2</integer>

    <!-- Navigation bar: enable dead zone -->
    <bool name="config_useDeadZone">false</bool>

    <!-- Navigation bar: auto-dim when wallpaper not visible -->
    <bool name="config_navigation_bar_enable_auto_dim_no_visible_wallpaper">false</bool>

    <!-- Lock screen display timeout (milliseconds) -->
    <integer name="config_lockScreenDisplayTimeout">15000</integer>

    <!-- Enable custom lockscreen shortcuts -->
    <bool name="custom_lockscreen_shortcuts_enabled">true</bool>

    <!-- Enable long-press to customize lock screen -->
    <bool name="long_press_keyguard_customize_lockscreen_enabled">true</bool>
</resources>
```

**res/values/dimens.xml** —— 尺寸覆盖：

```xml
<?xml version="1.0" encoding="utf-8"?>
<resources>
    <!-- Status bar height (slightly taller for better touch targets) -->
    <dimen name="status_bar_height">28dp</dimen>

    <!-- Status bar padding -->
    <dimen name="status_bar_padding_start">8dp</dimen>
    <dimen name="status_bar_padding_end">8dp</dimen>
    <dimen name="status_bar_padding_top">0dp</dimen>

    <!-- Quick settings tile padding -->
    <dimen name="qs_tile_margin_horizontal">4dp</dimen>

    <!-- Rounded corner radius for QS tiles -->
    <dimen name="qs_corner_radius">16dp</dimen>
</resources>
```

**res/values/colors.xml** —— 颜色覆盖：

```xml
<?xml version="1.0" encoding="utf-8"?>
<resources>
    <!-- Status bar icon tint in light mode -->
    <color name="light_mode_icon_color_single_tone">#FF212121</color>

    <!-- Status bar icon tint in dark mode -->
    <color name="dark_mode_icon_color_single_tone">#FFFAFAFA</color>
</resources>
```

### 65.7.3 定制状态栏布局

状态栏布局定义在：

```
frameworks/base/packages/SystemUI/res/layout/status_bar.xml
```

根视图是 `PhoneStatusBarView`，它包含：

```xml
<!-- frameworks/base/packages/SystemUI/res/layout/status_bar.xml (structure) -->
<PhoneStatusBarView>
    <ImageView android:id="@+id/notification_lights_out" />
    <LinearLayout android:id="@+id/status_bar_contents">
        <FrameLayout android:id="@+id/status_bar_start_side_container">
            <!-- Notification icons, clock -->
        </FrameLayout>
        <android.widget.Space />
        <LinearLayout android:id="@+id/status_bar_end_side_content">
            <!-- System icons (wifi, battery, etc.) -->
        </LinearLayout>
    </LinearLayout>
</PhoneStatusBarView>
```

若要定制状态栏布局而无需修改源码，可以：

1. **将时钟移至中间或右侧** —— 通过 RRO 覆盖布局
2. **添加自定义状态栏图标** —— 添加可绘制对象（drawable）覆盖层
3. **更改电池图标样式** —— 覆盖 `battery_percentage_view.xml`

如需进行更深层的修改（例如添加新的状态栏指示器），则需要直接修改 SystemUI 源码。

### 65.7.4 修改快速设置磁贴

快速设置磁贴在 SystemUI 的 Dagger 依赖注入图中注册。若要添加自定义磁贴：

**第 1 步：创建磁贴类**

```java
// frameworks/base/packages/SystemUI/src/com/android/systemui/qs/tiles/BookModeTile.java
package com.android.systemui.qs.tiles;

import android.content.Intent;
import android.os.Handler;
import android.os.Looper;
import android.service.quicksettings.Tile;
import android.view.View;

import com.android.internal.logging.MetricsLogger;
import com.android.systemui.dagger.qualifiers.Background;
import com.android.systemui.dagger.qualifiers.Main;
import com.android.systemui.plugins.qs.QSTile;
import com.android.systemui.qs.QSHost;
import com.android.systemui.qs.tileimpl.QSTileImpl;
import com.android.systemui.res.R;

import javax.inject.Inject;

/**
 * Quick Settings tile for AospBook's custom "Book Mode" feature.
 * Toggles a hypothetical reading mode that adjusts display warmth
 * and reduces blue light.
 */
public class BookModeTile extends QSTileImpl<QSTile.BooleanState> {
    private boolean mEnabled = false;

    @Inject
    public BookModeTile(
            QSHost host,
            @Background Looper backgroundLooper,
            @Main Handler mainHandler) {
        super(host, backgroundLooper, mainHandler);
    }

    @Override
    public BooleanState newTileState() {
        return new BooleanState();
    }

    @Override
    protected void handleClick(View view) {
        mEnabled = !mEnabled;
        refreshState();
    }

    @Override
    protected void handleUpdateState(BooleanState state, Object arg) {
        state.value = mEnabled;
        state.label = "Book Mode";
        state.contentDescription = "Book Mode";
        state.state = mEnabled ? Tile.STATE_ACTIVE : Tile.STATE_INACTIVE;
        state.icon = ResourceIcon.get(mEnabled
            ? R.drawable.ic_book_mode_on
            : R.drawable.ic_book_mode_off);
    }

    @Override
    public int getMetricsCategory() {
        return MetricsLogger.QS_CUSTOM;
    }

    @Override
    public Intent getLongClickIntent() {
        return new Intent("com.aospbook.action.BOOK_MODE_SETTINGS");
    }

    @Override
    public CharSequence getTileLabel() {
        return "Book Mode";
    }
}
```

**第 2 步：在磁贴工厂中注册磁贴**

必须将磁贴添加到 `QSModule` 或 `QSTileHost` 中，以便其实例化。具体机制取决于 AOSP 版本——当前 AOSP 使用 Dagger 的 `@IntoMap` 注解。

### 65.7.5 SystemUI 的主题覆盖

Material You（Android 12+）使用动态颜色提取。若要为 ROM 设置默认配色方案，请使用主题覆盖：

```xml
<!-- device/AospBook/bookphone/overlay/BookSystemUIOverlay/res/values/styles.xml -->
<resources>
    <!-- Override the default accent color seed -->
    <!-- This affects Material You theming when no wallpaper-extracted color is available -->
    <color name="system_accent1_500">#1A73E8</color>  <!-- Google Blue -->
    <color name="system_accent2_500">#5F6368</color>  <!-- Gray -->
    <color name="system_accent3_500">#34A853</color>  <!-- Green -->
</resources>
```

### 65.7.6 定制导航栏

导航栏的配置由系统属性和框架配置控制：

```makefile
# In device.mk -- force gesture navigation as default
PRODUCT_PRODUCT_PROPERTIES += \
    ro.boot.vendor.overlay.theme=com.android.internal.systemui.navbar.gestural

# Or force 3-button navigation:
# ro.boot.vendor.overlay.theme=com.android.internal.systemui.navbar.threebutton
```

若要定制导航栏按钮图标，请覆盖导航栏覆盖包中的可绘制对象：

```
frameworks/base/packages/overlays/NavigationBarMode*/
```

### 65.7.7 SystemUI 构建集成

SystemUI 通过以下方式作为系统应用构建：

```
frameworks/base/packages/SystemUI/Android.bp
```

若要包含您的修改，请确保任何新的源文件均已添加到构建文件的 `srcs` 列表中，或放置在已通过 glob 模式包含的目录中。

---
## 65.8 构建与刷写（Building and Flashing）

### 65.8.1 构建命令（Build Command）

在设备配置就绪后，构建 ROM：

```bash
# Source the environment (if not already done)
source build/envsetup.sh

# Select our target
lunch bookphone-trunk_staging-userdebug

# Build everything
# 'm' is the AOSP build command (wrapper around Soong/Ninja)
m

# Or with explicit parallelism:
m -j$(nproc)
```

`m` 命令：

1. 执行 Soong 以处理所有 `Android.bp` 文件
2. 执行 Kati 以处理所有 `Android.mk` 文件
3. 在输出目录中生成 Ninja 格式的构建图（build graph）
4. 调用构建执行器（Android 17 中默认使用 Siso，若设置 `SOONG_NINJA=ninja` 则使用经典 Ninja）来运行构建计划（build plan）

### 65.8.2 构建输出结构（Build Output Structure）

成功构建后，输出位于 `out/target/product/bookdevice/`：

```
out/target/product/bookdevice/
    android-info.txt            # Build info for fastboot
    boot.img                    # Kernel + ramdisk
    vendor_boot.img             # Vendor ramdisk
    super.img                   # Dynamic partitions container
    system.img                  # System partition image
    system_ext.img              # System extension partition
    vendor.img                  # Vendor partition image
    product.img                 # Product partition image
    userdata.img                # Empty userdata partition
    cache.img                   # Cache partition
    ramdisk.img                 # Root ramdisk
    kernel-ranchu               # Kernel binary
    system/                     # Staging directory for system partition
    vendor/                     # Staging directory for vendor partition
    product/                    # Staging directory for product partition
    obj/                        # Intermediate build objects
    symbols/                    # Unstripped binaries (for debugging)
```

### 65.8.3 理解分区镜像（Partition Images）

```mermaid
graph TD
    subgraph "super.img (Dynamic Partitions)"
        A["system.img"] --> A1["Framework, apps, libraries"]
        B["system_ext.img"] --> B1["System extensions"]
        C["vendor.img"] --> C1["HALs, firmware, vendor apps"]
        D["product.img"] --> D1["Product customizations, our apps"]
        E["system_dlkm.img"] --> E1["Dynamic kernel modules"]
    end

    F["boot.img"] --> F1["Kernel + generic ramdisk"]
    G["vendor_boot.img"] --> G1["Vendor ramdisk + kernel modules"]
    H["userdata.img"] --> H1["User data (empty at build time)"]

    style D fill:#fff3e0
```

### 65.8.4 启动模拟器（Launching the Emulator）

AOSP 构建系统包含一个 `emulator` 命令，该命令使用刚刚构建的镜像启动 Android 模拟器：

```bash
# Launch the emulator with our custom ROM
emulator

# With additional options:
emulator \
    -gpu swiftshader_indirect \   # Software GPU (works in headless VMs)
    -memory 4096 \                # 4 GB RAM
    -cores 4 \                    # 4 CPU cores
    -no-snapshot \                # Start fresh
    -verbose                      # Debug output
```

模拟器会自动从 `$ANDROID_PRODUCT_OUT`（即 `out/target/product/bookdevice/`）获取镜像。

关键模拟器标志：

| 标志 | 描述 |
|------|-------------|
| `-gpu host` | 使用宿主机 GPU 加速（最快，需要 GPU） |
| `-gpu swiftshader_indirect` | 软件渲染（通用方案） |
| `-memory <MB>` | 客户机 RAM（单位 MB） |
| `-cores <N>` | 客户机 CPU 核心数 |
| `-no-snapshot` | 不使用快速启动快照（quickboot snapshot） |
| `-wipe-data` | 重置用户数据分区（userdata） |
| `-writable-system` | 允许写入系统分区 |
| `-show-kernel` | 在终端显示内核日志 |
| `-logcat '*:V'` | 在终端显示 logcat |
| `-selinux permissive` | 将 SELinux 设置为宽松模式（permissive，用于调试） |

### 65.8.5 刷写到物理设备（Flashing to a Physical Device）

对于物理设备，使用 `fastboot`：

```bash
# Reboot device into bootloader
adb reboot bootloader

# Flash all images at once
fastboot flashall

# Or flash individual partitions:
fastboot flash boot boot.img
fastboot flash vendor_boot vendor_boot.img
fastboot flash super super.img
# fastboot flash userdata userdata.img  # Warning: this wipes user data!

# Reboot
fastboot reboot
```

对于使用动态分区（dynamic partitions，Android 10+）的设备，可能需要结合 `super` 镜像使用 `fastboot flash`，或使用 `fastbootd` 模式：

```bash
# Enter fastbootd (userspace fastboot)
fastboot reboot fastboot

# Flash dynamic partition images
fastboot flash system system.img
fastboot flash system_ext system_ext.img
fastboot flash vendor vendor.img
fastboot flash product product.img

# Reboot
fastboot reboot
```

### 65.8.6 增量构建（Incremental Builds）

首次完整构建后，增量构建（incremental builds）仅重新构建发生变更的模块，速度会大幅提升：

```bash
# Rebuild only changed modules
m

# Rebuild a specific module
m BookSampleApp

# Rebuild SystemUI only
m SystemUI

# Rebuild the system image (after rebuilding individual modules)
m systemimage

# Rebuild the product image
m productimage

# Rebuild a specific image
make vendorimage
```

增量构建技巧：

| 操作 | 耗时 | 命令 |
|-----------|------|---------|
| 完整构建（首次） | 2-4 小时 | `m` |
| 完整构建（使用 ccache） | 30-60 分钟 | `m` |
| Java 变更后重新构建 | 1-5 分钟 | `m ModuleName` |
| C++ 变更后重新构建 | 2-10 分钟 | `m ModuleName` |
| 重新构建系统镜像 | 5-15 分钟 | `m systemimage` |
| 资源变更后重新构建 | 1-3 分钟 | `m ModuleName` |
| Makefile 变更后重新构建 | 10-30 分钟 | `m`（Soong 重新分析） |

### 65.8.7 构建变体（Build Variants）及其影响

| 变体 | `ro.debuggable` | `adb` 默认状态 | 优化程度 | 用途 |
|---------|-----------------|---------------|---------------|-----|
| `user` | 0 | 关闭 | 完整（proguard、混淆） | 发布版（Release） |
| `userdebug` | 1 | 开启 | 部分（保留部分调试信息） | 开发版（Development） |
| `eng` | 1 | 开启，已 root | 最少（无 proguard） | 深度调试 |

构建变体影响：

- `adb root` 是否可用
- 系统分区是否可写
- Proguard/R8 优化级别
- 是否包含调试工具（strace、valgrind 等）
- SELinux 模式（`eng` 有时默认宽松模式）

```bash
# Build a release (user) image
lunch bookphone-trunk_staging-user
m

# Build a debug (eng) image
lunch bookphone-trunk_staging-eng
m
```

### 65.8.8 构建系统故障排除（Build System Troubleshooting）

常见构建错误及解决方法：

| 错误信息 | 原因 | 解决方法 |
|-------|-------|----------|
| `No rule to make target` | 模块未找到 | 检查 `PRODUCT_PACKAGES` 及 `Android.bp` 模块名 |
| `ninja: error: depends on nonexistent` | 缺少依赖 | 将依赖项添加到 `static_libs` 或 `shared_libs` |
| `SELinux denials` | 缺少 SELinux 策略 | 添加 `allow` 规则，运行 `audit2allow` |
| `FAILED: out/.../module.jar` | Java 编译错误 | 检查源码语法和导入语句 |
| `Insufficient disk space` | 构建输出超出磁盘容量 | 释放空间或将 `out/` 移至更大磁盘 |
| `Killed (out of memory)` | 链接时内存不足（OOM） | 减少 `-j` 并行数或增加交换空间 |

### 65.8.9 16 KB 页面大小（Page Size）

一项会影响 Android 17 ROM 中所有原生二进制文件的变更，是转向 **16 KB 内存页面大小**。现代 arm64 SoC 可以使用 16 KB 基础页面（而非传统的 4 KB）运行 MMU；这样做可以减少 TLB 缺失（TLB misses）并提高吞吐量，但这意味着所有原生代码（`.so` 文件、可执行文件）必须以可加载段按 16 KB 对齐的方式布局。

构建系统在 64 位目标上已默认采用此设置。`build/make/core/config.mk` 将 arm64 和 x86_64 的最大支持页面大小设置为 16384：

```makefile
# build/make/core/config.mk (key excerpt)
else ifeq (,$(filter arm64 x86_64,$(TARGET_ARCH)))
  # > 4096 only supported on arm64 and x86_64
  TARGET_MAX_PAGE_SIZE_SUPPORTED := 4096
else
  # The default binary alignment for userspace is 16384.
  TARGET_MAX_PAGE_SIZE_SUPPORTED := 16384
endif
```

因此，您通过 Soong 从源码构建的二进制文件已经兼容 16 KB。可能出问题的是**预编译的 `.so` 文件**，它们可能内置于预编译 APK 或供应商 blob 中，并且由旧工具链按 4 KB 对齐链接。这类库在 4 KB 内核上加载正常，但在 16 KB 内核上映射失败。

在开发和测试过程中，有两个关键开关：

| 机制 | 位置 | 作用 |
|-----------|-------|--------|
| `TARGET_MAX_PAGE_SIZE_SUPPORTED` | `build/make/core/config.mk`（自动） | 原生模块的段对齐，arm64/x86_64 默认为 16384 |
| `TARGET_BOOTS_16K` | `BoardConfig.mk` | 标记该板卡实际启动 16 KB 内核（`build/make/core/android_soong_config_vars.mk`） |
| `PRODUCT_16K_DEVELOPER_OPTION` | 产品 Makefile | 暴露运行时“以 16KB 页面大小启动”开发者开关；设置 `ro.product.build.16k_page.enabled`（`build/make/core/sysprop_config.mk`） |

模拟器附带了专用的 16 KB 产品，以便您无需真实硬件即可验证对齐情况。`device/generic/goldfish/64bitonly/product/sdk_phone16k_x86_64.mk`（及其 arm64 变体）继承了 16 KB 板卡细节（`device/generic/goldfish/board/emu64x16k/details.mk`）和一个 16 KB 命令行内核（`device/generic/goldfish/board/kernel/x86_64_16k.mk`）。构建并启动其中一个目标，以确认您的预编译文件能够正常映射：

```bash
lunch sdk_phone16k_x86_64-trunk_staging-userdebug
m
emulator
# On the device, confirm the live page size:
adb shell getconf PAGE_SIZE        # prints 16384 on a 16 KB build
adb shell getprop ro.product.build.16k_page.enabled
```

如果某个预编译文件在 16 KB 目标上加载失败，请重新从源码构建（它会自动采用 16 KB 对齐），或使用 16 KB `max-page-size` 重新链接。现在，在将 ROM 升级至 Android 17 时，审计预编译文件的 16 KB 兼容性已成为标准步骤。

---
## 65.9 调试你的 ROM

### 65.9.1 logcat —— 主要的调试工具

`logcat` 是 Android 通用的调试工具。它读取内核环缓冲区以及 Android 日志守护进程。

```bash
# Basic logcat (all messages)
adb logcat

# Filter by tag
adb logcat -s BookService:V

# Filter by priority (Verbose, Debug, Info, Warn, Error, Fatal)
adb logcat '*:W'    # Only warnings and above

# Filter by multiple tags
adb logcat BookService:V BookSampleApp:D '*:S'

# Format options
adb logcat -v threadtime    # Show thread ID and timestamp
adb logcat -v color         # Colorized output
adb logcat -v long          # Detailed format

# Save to file
adb logcat -d > logcat.txt  # Dump and exit
adb logcat -f /sdcard/logcat.txt  # Write to device

# Clear the log buffer
adb logcat -c

# Show kernel log (dmesg via logcat)
adb logcat -b kernel
```

### 65.9.2 dumpsys —— 查询系统服务

`dumpsys` 打印系统服务的内部状态。对于调试服务问题至关重要：

```bash
# List all available services
adb shell dumpsys -l

# Query a specific service
adb shell dumpsys activity
adb shell dumpsys window
adb shell dumpsys package com.aospbook.sample
adb shell dumpsys overlay    # RRO overlay state

# Our custom service (if we implemented dump())
adb shell dumpsys aospbook

# Query with timeout (useful for stuck services)
adb shell dumpsys -t 10 activity

# Common dumpsys targets for ROM debugging:
adb shell dumpsys activity activities  # Activity stack
adb shell dumpsys window displays      # Display information
adb shell dumpsys package              # All package info
adb shell dumpsys meminfo              # Memory usage
adb shell dumpsys battery              # Battery state
adb shell dumpsys alarm                # Scheduled alarms
adb shell dumpsys jobscheduler         # Scheduled jobs
adb shell dumpsys notification         # Notification state
```

### 65.9.3 bugreport —— 全面的系统快照

bugreport 捕获某一时刻的整个系统状态：

```bash
# Generate a bugreport (saves to device, then pulls)
adb bugreport bugreport.zip

# The ZIP contains:
#   bugreport-<device>-<date>.txt  # Main report (huge)
#   dumpstate_board.bin            # Board-specific dump
#   FS/                            # File system snapshots
#   proto/                         # Protobuf data
```

bugreport 包含 logcat、所有服务的 dumpsys 输出、内核日志、进程列表、文件系统信息等。它是问题调查的主要依据。

### 65.9.4 Perfetto —— 性能追踪

Perfetto 是 AOSP 的现代追踪系统。它取代了旧的 `systrace` 工具。

```bash
# Record a 10-second trace with common categories
adb shell perfetto \
    --txt \
    --config - \
    --out /data/misc/perfetto-traces/trace.perfetto-trace \
    << 'EOF'
buffers: {
    size_kb: 63488
    fill_policy: RING_BUFFER
}
data_sources: {
    config {
        name: "linux.ftrace"
        ftrace_config {
            ftrace_events: "sched/sched_switch"
            ftrace_events: "power/suspend_resume"
            ftrace_events: "sched/sched_wakeup"
            ftrace_events: "sched/sched_wakeup_new"
            ftrace_events: "sched/sched_process_exit"
            ftrace_events: "sched/sched_process_free"
            ftrace_events: "task/task_newtask"
            ftrace_events: "task/task_rename"
            atrace_categories: "am"
            atrace_categories: "wm"
            atrace_categories: "view"
            atrace_categories: "gfx"
            atrace_categories: "input"
        }
    }
}
data_sources: {
    config {
        name: "linux.process_stats"
    }
}
duration_ms: 10000
EOF

# Pull the trace
adb pull /data/misc/perfetto-traces/trace.perfetto-trace .

# Open in the Perfetto UI
# https://ui.perfetto.dev/
```

### 65.9.5 Winscope —— 窗口和图层追踪

Winscope 捕获窗口管理器（Window Manager）和 SurfaceFlinger 的状态转换，对于调试 UI 布局问题至关重要：

```bash
# Start window trace
adb shell cmd window tracing start

# ... reproduce the issue ...

# Stop and collect trace
adb shell cmd window tracing stop
adb pull /data/misc/wmtrace/wm_trace.winscope .

# Start layer trace (SurfaceFlinger)
adb shell su -c 'service call SurfaceFlinger 1025 i32 1'

# Stop layer trace
adb shell su -c 'service call SurfaceFlinger 1025 i32 0'
adb pull /data/misc/wmtrace/layers_trace.winscope .

# Open traces in Winscope:
# https://winscope.googleplex.com/ (internal)
# Or use the local Winscope included in the AOSP tree:
# development/tools/winscope/
```

### 65.9.6 调试启动问题

当你的自定义 ROM 无法启动时：

```mermaid
flowchart TD
    A["ROM doesn't boot"] --> B{Shows boot animation?}
    B -->|Yes| C{Animation loops forever?}
    B -->|No| D{Shows bootloader?}

    C -->|Yes| E["System server crash loop"]
    C -->|No| F["Late boot issue"]

    D -->|Yes| G["Kernel panic or init failure"]
    D -->|No| H["Bootloader/flash issue"]

    E --> E1["adb logcat -b all | grep -E 'FATAL|Crash|E System'"]
    E --> E2["Check SELinux: adb shell getenforce"]
    E --> E3["Try: adb shell setprop persist.sys.rescue_level 1"]

    F --> F1["adb logcat -s ActivityManager"]
    F --> F2["adb shell dumpsys activity"]

    G --> G1["emulator -show-kernel -verbose"]
    G --> G2["Check kernel cmdline and fstab"]

    H --> H1["Verify images: file *.img"]
    H --> H2["Re-flash with fastboot flashall -w"]

    style A fill:#ffcdd2
    style E fill:#fff3e0
    style F fill:#fff3e0
    style G fill:#ffcdd2
    style H fill:#ffcdd2
```

**常见的启动问题及解决方案：**

1. **启动循环（动画永不结束）**

```bash
# Check system_server logs:
adb logcat -b all | grep -E "FATAL|System.err|AndroidRuntime" | head -50

# Most common cause: missing SELinux policy
# Temporarily set permissive for debugging:
adb shell setenforce 0
# Then find the denials:
adb logcat | grep "avc: denied"
```

2. **自定义服务中的崩溃**

```bash
# Check if system_server is restarting:
adb logcat -s ActivityManager | grep "Start proc"

# Check for our service specifically:
adb logcat -s BookService

# Full exception traces:
adb logcat -s AndroidRuntime
```

3. **缺少模块/库**

```bash
# Check if the module was installed:
adb shell ls /product/app/BookSampleApp/
adb shell ls /system/framework/BookService.jar

# Check the build output:
ls out/target/product/bookdevice/product/app/BookSampleApp/
```

### 65.9.7 SELinux 调试

SELinux 拒绝是自定义 ROM 中最常见的问题原因：

```bash
# Check SELinux mode
adb shell getenforce
# Expected: Enforcing

# View SELinux denials
adb logcat | grep "avc: denied"

# Example denial:
# avc: denied { add } for service=aospbook pid=1234
#   scontext=u:r:system_server:s0
#   tcontext=u:object_r:default_android_service:s0
#   tclass=service_manager

# Generate policy from denials using audit2allow:
adb logcat -d | grep "avc: denied" | audit2allow -p out/target/product/bookdevice/vendor/etc/selinux/

# This outputs allow rules you can add to your .te files
```

### 65.9.8 调试工具链

```mermaid
graph LR
    A["Issue Reported"] --> B["logcat"]
    B --> C{Type?}
    C -->|Crash| D["tombstone + stack trace"]
    C -->|ANR| E["traces.txt + dumpsys"]
    C -->|Performance| F["Perfetto trace"]
    C -->|UI Layout| G["Winscope + dump view hierarchy"]
    C -->|SELinux| H["avc: denied + audit2allow"]
    C -->|Service| I["dumpsys {service}"]

    D --> J["addr2line / ndk-stack"]
    E --> K["Analyze main/binder thread blocks"]
    F --> L["ui.perfetto.dev"]
    G --> M["Winscope viewer"]

    style A fill:#ffcdd2
    style L fill:#e8f5e9
    style M fill:#e8f5e9
```

### 65.9.9 用于 ROM 开发的有用 adb 命令

```bash
# ============================================================
# System Properties
# ============================================================
adb shell getprop ro.build.fingerprint
adb shell getprop ro.aospbook.version
adb shell getprop | grep aospbook

# ============================================================
# Package Management
# ============================================================
adb shell pm list packages | grep aospbook
adb shell pm path com.aospbook.sample
adb shell pm dump com.aospbook.sample | head -50

# ============================================================
# Service Management
# ============================================================
adb shell service list | grep aospbook
adb shell service check aospbook

# ============================================================
# Process Information
# ============================================================
adb shell ps -A | grep -E "system_server|aospbook"
adb shell dumpsys meminfo system_server

# ============================================================
# File System
# ============================================================
adb shell mount | grep -E "system|vendor|product"
adb shell df -h
adb shell ls -la /product/overlay/

# ============================================================
# RRO Overlay Status
# ============================================================
adb shell cmd overlay list
adb shell cmd overlay dump com.aospbook.overlay.framework
adb shell cmd overlay enable com.aospbook.overlay.framework
adb shell cmd overlay disable com.aospbook.overlay.framework

# ============================================================
# Boot Diagnostics
# ============================================================
adb shell dmesg | tail -100
adb shell cat /proc/bootconfig
adb shell cat /proc/cmdline
adb shell uptime
```

---
## 65.10 分发（Distribution）

### 65.10.1 签名概述（Signing Overview）

Android 使用代码签名来确保每个 APK 和系统映像（system image）的完整性和真实性。AOSP 中使用四种关键密钥类型：

| 密钥（Key） | 文件对（File Pair） | 用途（Purpose） |
|-------------|---------------------|-----------------|
| **testkey** | `testkey.pk8` / `testkey.x509.pem` | 默认开发签名（Default development signing） |
| **platform** | `platform.pk8` / `platform.x509.pem` | 使用 `android.uid.system` 的系统应用（System apps with `android.uid.system`） |
| **shared** | `shared.pk8` / `shared.x509.pem` | 共享数据（联系人、电话）的应用（Apps that share data (Contacts, Phone)） |
| **media** | `media.pk8` / `media.x509.pem` | 媒体/下载应用（Media/download apps） |

这些默认密钥位于：

```
build/make/target/product/security/
```

**关键提醒（CRITICAL）**：该目录中的密钥是公开已知的测试密钥（test keys）。任何使用这些密钥发布的 ROM 都极易受到攻击——任何人都可以用相同的密钥签署恶意 APK，并且该 APK 会被接受为系统更新。

`build/make/target/product/security/README` 中的 README 明确警告：

> "此目录中的测试密钥仅用于开发，绝不能用于签署公开发布映像（publicly released images）中的软件包。"

### 65.10.2 生成发布密钥（Generating Release Keys）

生成您自己独特的密钥：

```bash
# Create a directory for your keys
mkdir -p device/AospBook/bookphone/keys
cd device/AospBook/bookphone/keys

# The make_key tool is provided by AOSP:
SUBJECT='/C=US/ST=California/L=Mountain View/O=AospBook/OU=ROM/CN=AospBook/emailAddress=rom@aospbook.example.com'

# Generate each key pair
# This will prompt for a password -- use a strong one for release keys
# For development, you can press Enter for no password
../../../../../../development/tools/make_key releasekey "$SUBJECT"
../../../../../../development/tools/make_key platform "$SUBJECT"
../../../../../../development/tools/make_key shared "$SUBJECT"
../../../../../../development/tools/make_key media "$SUBJECT"

# Verify the generated files
ls -la
# Expected:
#   releasekey.pk8
#   releasekey.x509.pem
#   platform.pk8
#   platform.x509.pem
#   shared.pk8
#   shared.x509.pem
#   media.pk8
#   media.x509.pem
```

每次调用 `make_key` 会创建两个文件：

- `*.pk8` —— 以 PKCS#8 DER 格式存储的私钥（private key）
- `*.x509.pem` —— 以 X.509 PEM 格式存储的公钥证书（public key certificate）

`development/tools/make_key` 接受可选的第三个参数来选择密钥类型：`rsa`（默认）或 `ec`。APK 签名方案（APK Signature Scheme）v3/v4 和现代 AVB 都支持 EC 密钥，因此如果您偏好椭圆曲线密钥，`make_key platform "$SUBJECT" ec` 是一个有效的选择。无论您选择什么，`.pk8` / `.x509.pem` 文件对都会被下方的签名工具以相同方式使用。

### 65.10.3 配置构建以使用发布密钥（Configuring the Build to Use Release Keys）

告诉构建系统使用您的密钥而不是测试密钥：

```makefile
# In device/AospBook/bookphone/bookphone.mk (or device.mk)

# Use our custom signing keys
PRODUCT_DEFAULT_DEV_CERTIFICATE := device/AospBook/bookphone/keys/releasekey

# Map APK signing to our keys
PRODUCT_CERTIFICATE_OVERRIDES := \
    testkey:device/AospBook/bookphone/keys/releasekey \
    platform:device/AospBook/bookphone/keys/platform \
    shared:device/AospBook/bookphone/keys/shared \
    media:device/AospBook/bookphone/keys/media
```

### 65.10.4 签署构建（Signing the Build）

有两种签署方法：

**方法 1：在构建期间签署（开发阶段）**

设置 `PRODUCT_DEFAULT_DEV_CERTIFICATE` 后，所有 APK 会在构建期间自动签名。这是最简单的方法。

**方法 2：构建后签署（发布阶段）**

对于生产发布，先构建，然后单独签署：

```bash
# Step 1: Build target-files package
m dist

# The target-files ZIP is at:
# out/dist/bookphone-target_files-<build_id>.zip

# Step 2: Sign all APKs in the target-files.
#   -d <dir> is the short form of --default_key_mappings: every APK that the
#            stock build signed with testkey/platform/shared/media is re-signed
#            with the matching key name found in <dir>.
#   -o       also re-signs (replaces) the OTA verification keys with the
#            release key in that directory.
python3 build/make/tools/releasetools/sign_target_files_apks.py \
    -o \
    -d device/AospBook/bookphone/keys \
    out/dist/bookphone-target_files-*.zip \
    out/dist/bookphone-target_files-signed.zip

# Step 3: Generate signed images from the signed target-files
python3 build/make/tools/releasetools/img_from_target_files.py \
    out/dist/bookphone-target_files-signed.zip \
    out/dist/bookphone-img-signed.zip
```

### 65.10.5 OTA 包生成（OTA Package Generation）

OTA（Over The Air）包允许您向现有用户分发更新。

**完整 OTA 包**（包含完整映像）：

```bash
# Generate from target-files
python3 build/make/tools/releasetools/ota_from_target_files.py \
    --package_key device/AospBook/bookphone/keys/releasekey \
    out/dist/bookphone-target_files-signed.zip \
    out/dist/bookphone-ota-full.zip
```

**增量 OTA 包**（仅包含与之前构建的差异）：

```bash
# Generate incremental OTA (from v1 to v2)
python3 build/make/tools/releasetools/ota_from_target_files.py \
    --package_key device/AospBook/bookphone/keys/releasekey \
    -i out/dist/bookphone-v1-target_files-signed.zip \
    out/dist/bookphone-v2-target_files-signed.zip \
    out/dist/bookphone-ota-v1-to-v2.zip
```

`build/make/tools/releasetools/` 还提供了一些更精简的 OTA 辅助工具，在 ROM 调试阶段很方便：

- `ota_from_raw_img.py` 直接从一组 `.img` 文件构建 A/B 负载（payload），而不是完整的 target-files 包，当您只想推送一个或两个重新分区的映像时很方便。
- `create_brick_ota.py` 生成一个恢复包（recovery package），该包会擦除 AVB/`vbmeta` 分区以故意“变砖”设备（用于 RMA/安全擦除流程），这提醒我们 OTA 负载本质上只是一组针对分区的已签名指令。

这些工具是对本节其余部分使用的 `ota_from_target_files.py` 路径的补充，而非替代。

**OTA 生成工作流：**

```mermaid
graph TD
    A["m dist"] --> B["target_files.zip"]
    B --> C["sign_target_files_apks.py"]
    C --> D["signed_target_files.zip"]
    D --> E["ota_from_target_files.py"]
    D --> F["img_from_target_files.py"]
    E --> G["Full OTA .zip"]
    F --> H["Flashable images .zip"]

    I["Previous build's target_files.zip"] --> J["ota_from_target_files.py -i"]
    D --> J
    J --> K["Incremental OTA .zip"]

    style B fill:#fff3e0
    style G fill:#e8f5e9
    style H fill:#e8f5e9
    style K fill:#e8f5e9
```

### 65.10.6 OTA 包结构（OTA Package Structure）

OTA 包是一个已签名的 ZIP 文件，包含：

```
ota_package.zip
    META-INF/
        com/
            android/
                metadata.pb        # OTA metadata (protobuf)
                metadata           # Legacy metadata
            google/
                android/
                    update-binary  # The OTA installer binary
                    updater-script # Installation script
    payload.bin                    # The actual update payload
    payload_properties.txt         # Payload metadata
    care_map.pb                    # Block mapping for dm-verity
```

### 65.10.7 验证启动（Verified Boot）与 AVB

Android 验证启动（AVB）确保启动映像和分区未被篡改。对于面向真实设备的自定义 ROM：

```bash
# Generate AVB signing key
openssl genrsa -out avb_custom_key.pem 4096

# Extract the public key for embedding in the bootloader
avbtool extract_public_key --key avb_custom_key.pem --output avb_custom_key.bin
```

在 `BoardConfig.mk` 中配置：

```makefile
# Use custom AVB key
BOARD_AVB_KEY_PATH := device/AospBook/bookphone/keys/avb_custom_key.pem
BOARD_AVB_ALGORITHM := SHA256_RSA4096
```

### 65.10.8 构建指纹（Build Fingerprint）与属性

构建指纹（build fingerprint）是您 ROM 构建的唯一标识符。其格式如下：

```
BRAND/PRODUCT/DEVICE:VERSION/BUILD_ID/BUILD_NUMBER:VARIANT/KEYS
```

示例：

```
AospBook/bookphone/bookdevice:17/BP1A.250505.005/eng.builder.20250505:userdebug/release-keys
```

在您的产品 makefile 中设置它：

```makefile
# Custom build properties
PRODUCT_PROPERTY_OVERRIDES += \
    ro.build.display.id=AospBook-1.0-$(shell date +%Y%m%d) \
    ro.build.version.incremental=$(shell date +%Y%m%d%H%M%S) \
    ro.aospbook.version=1.0.0

# Build description (shown in Settings > About phone > Build number)
PRODUCT_BUILD_PROP_OVERRIDES += \
    BUILD_DISPLAY_ID=AospBook-1.0-$(shell date +%Y%m%d) \
    BUILD_VERSION_TAGS=release-keys
```

### 65.10.9 分发检查清单（Distribution Checklist）

在公开发布自定义 ROM 之前：

```
[ ] Generate unique signing keys (NEVER use test keys)
[ ] Sign all APKs with release keys
[ ] Build with the "user" variant (not userdebug/eng)
[ ] Verify SELinux is enforcing: adb shell getenforce
[ ] Remove debugging tools and backdoors
[ ] Test OTA update path (both full and incremental)
[ ] Verify all apps launch and function correctly
[ ] Check that permissions work correctly
[ ] Test boot time and basic performance
[ ] Generate SHA256 checksums for all distributed files
[ ] Write release notes documenting changes
[ ] Set up a distribution server for OTA updates
```

### 65.10.10 发布校验和（Publishing Checksums）

```bash
# Generate checksums for distribution files
sha256sum out/dist/bookphone-ota-full.zip > checksums.txt
sha256sum out/dist/bookphone-img-signed.zip >> checksums.txt

# Sign the checksums file with GPG for additional trust
gpg --sign --armor checksums.txt
```

---
## 65.11 高级：内核定制

### 65.11.1 AOSP 中的内核

AOSP 模拟器使用预构建的通用内核镜像（GKI）。x86_64 模拟器的内核配置定义在：

```
device/generic/goldfish/board/kernel/x86_64.mk
```

此文件显示：

```makefile
# device/generic/goldfish/board/kernel/x86_64.mk (key excerpts)
TARGET_KERNEL_USE ?= 6.12
KERNEL_ARTIFACTS_PATH := prebuilts/qemu-kernel/x86_64/$(TARGET_KERNEL_USE)
EMULATOR_KERNEL_FILE := $(KERNEL_ARTIFACTS_PATH)/kernel-$(TARGET_KERNEL_USE)
```

预构建的内核位于：

```
prebuilts/qemu-kernel/x86_64/6.12/
    kernel-6.12              # The kernel binary
    gki_modules/             # GKI kernel modules
    goldfish_modules/        # Emulator-specific modules
```

### 65.11.2 GKI 架构

Android 的通用内核镜像（GKI）将内核分离为：

```mermaid
graph TD
    subgraph "GKI Architecture"
        A["GKI Kernel (vmlinux)"] --> B["Core kernel"]
        A --> C["GKI modules (.ko)"]

        D["Vendor Kernel Modules"] --> E["Device-specific drivers"]
        D --> F["HAL kernel interfaces"]

        A --- G["KMI (Kernel Module Interface)"]
        D --- G
    end

    subgraph "Boot Flow"
        H["boot.img"] -->|contains| A
        I["vendor_boot.img"] -->|contains| D
        J["system_dlkm"] -->|contains| C
    end

    style G fill:#fff3e0
```

KMI（内核模块接口）是 GKI 内核与供应商模块之间的稳定 ABI，允许它们独立更新。

### 65.11.3 构建自定义内核

要为模拟器构建自定义内核：

```bash
# Clone the kernel source
mkdir -p ~/kernel && cd ~/kernel
repo init -u https://android.googlesource.com/kernel/manifest \
    -b common-android-mainline
repo sync -j$(nproc)

# Build the kernel with Kleaf (the Bazel-based kernel build, now the
# standard path; the legacy BUILD_CONFIG=... build/build.sh flow has been
# retired in current branches).
# For the x86_64 GKI used by the emulator:
tools/bazel run //common:kernel_x86_64_dist -- --dist_dir=out/x86_64/dist

# arm64 equivalent:
# tools/bazel run //common:kernel_aarch64_dist -- --dist_dir=out/aarch64/dist
```

Kleaf 将内核构建包装在 Bazel 规则中；`tools/bazel` 是已检入的启动器，`*_dist` 目标将内核镜像和模块暂存到你传递的 `--dist_dir` 中。以前存在于 `build.config.*` 文件中的构建配置现在以内核树中的 Bazel `kernel_build` 目标表示。

内核构建将其输出暂存到你传递的 `--dist_dir` 中：

```
out/x86_64/dist/
    bzImage                  # Kernel binary (x86_64)
    vmlinux                  # Uncompressed kernel (for debugging)
    System.map               # Symbol map
    *.ko                     # Kernel modules
```

### 65.11.4 将自定义内核与模拟器一起使用

```bash
# Option 1: Copy into the goldfish kernel prebuilts the build consumes
cp out/x86_64/dist/bzImage \
    prebuilts/qemu-kernel/x86_64/6.12/kernel-6.12

# Option 2: Specify at emulator launch
emulator -kernel /path/to/custom/bzImage

# Option 3: Set in build config
# In x86_64.mk:
# EMULATOR_KERNEL_FILE := /path/to/custom/kernel
```

### 65.11.5 添加自定义内核模块

内核模块在不重建整个内核的情况下扩展内核功能。对于模拟器，供应商特定的模块从供应商 ramdisk 加载。

**创建简单的内核模块：**

```c
// device/AospBook/bookphone/kernel_modules/bookmodule/bookmodule.c
#include <linux/init.h>
#include <linux/module.h>
#include <linux/kernel.h>

MODULE_LICENSE("GPL");
MODULE_AUTHOR("AospBook");
MODULE_DESCRIPTION("AospBook sample kernel module");
MODULE_VERSION("1.0");

static int __init bookmodule_init(void)
{
    printk(KERN_INFO "BookModule: Loaded (AospBook ROM kernel module)\n");
    return 0;
}

static void __exit bookmodule_exit(void)
{
    printk(KERN_INFO "BookModule: Unloaded\n");
}

module_init(bookmodule_init);
module_exit(bookmodule_exit);
```

**外部树模块的 Makefile：**

```makefile
# device/AospBook/bookphone/kernel_modules/bookmodule/Makefile
obj-m += bookmodule.o

KERNEL_SRC ?= /path/to/kernel/source

all:
	$(MAKE) -C $(KERNEL_SRC) M=$(PWD) modules

clean:
	$(MAKE) -C $(KERNEL_SRC) M=$(PWD) clean
```

**构建并安装：**

```bash
# Build the module against the emulator kernel
cd device/AospBook/bookphone/kernel_modules/bookmodule
make KERNEL_SRC=~/kernel/common ARCH=x86_64 CROSS_COMPILE=x86_64-linux-gnu-

# The module is at:
ls bookmodule.ko

# Test on the emulator:
adb root
adb push bookmodule.ko /data/local/tmp/
adb shell insmod /data/local/tmp/bookmodule.ko
adb shell dmesg | grep BookModule
# Expected: BookModule: Loaded (AospBook ROM kernel module)

# Unload:
adb shell rmmod bookmodule
```

### 65.11.6 在内核构建中包含内核模块

要自动将模块包含在构建中：

```makefile
# In device.mk
PRODUCT_COPY_FILES += \
    device/AospBook/bookphone/kernel_modules/bookmodule/bookmodule.ko:$(TARGET_COPY_OUT_VENDOR)/lib/modules/bookmodule.ko

# Or add to the vendor ramdisk modules (loaded at boot):
BOARD_VENDOR_RAMDISK_KERNEL_MODULES += \
    device/AospBook/bookphone/kernel_modules/bookmodule/bookmodule.ko
```

要在启动时自动加载，请添加到 init 脚本：

```
# device/AospBook/bookphone/init/init.bookphone.rc
on boot
    insmod /vendor/lib/modules/bookmodule.ko
```

### 65.11.7 内核配置调优

内核配置（`defconfig`）控制哪些功能被编译到内核中。对于模拟器：

```bash
# View current kernel config on a running device
adb shell cat /proc/config.gz | gunzip > current_config.txt

# Or from the kernel build:
cat out/android-mainline/.config
```

自定义 ROM 的常见内核配置调整：

| 配置选项 | 默认值 | 自定义值 | 用途 |
|---------------|---------|--------|---------|
| `CONFIG_HZ` | 250 | 1000 | 更高的时钟频率以提高响应性 |
| `CONFIG_SCHED_AUTOGROUP` | n | y | 自动组调度 |
| `CONFIG_TCP_CONG_BBR` | n | y | BBR 拥塞控制 |
| `CONFIG_ZRAM` | m | y | 压缩 RAM 交换 |
| `CONFIG_KSM` | n | y | 内核同页合并 |
| `CONFIG_TRANSPARENT_HUGEPAGE` | n | y | 透明大页 |

### 65.11.8 内核模块生命周期

```mermaid
graph TD
    A["Board-level ramdisk modules"] -->|"BOARD_VENDOR_RAMDISK_KERNEL_MODULES"| B["Loaded in first_stage_init"]
    C["Vendor kernel modules"] -->|"BOARD_VENDOR_KERNEL_MODULES"| D["Loaded by init.rc"]
    E["System DLKM modules"] -->|"BOARD_SYSTEM_KERNEL_MODULES"| F["Loaded after system mount"]

    B --> G["Essential for mounting partitions"]
    D --> H["Hardware drivers, sensors, etc."]
    F --> I["Optional kernel features"]

    subgraph "Module Loading Order"
        G --> H
        H --> I
    end
```

Goldfish 模拟器在 `device/generic/goldfish/board/kernel/x86_64.mk` 中定义了对于早期启动至关重要的特定 ramdisk 模块：

```makefile
RAMDISK_KERNEL_MODULES := \
    virtio_dma_buf.ko \
    virtio-rng.ko \

RAMDISK_SYSTEM_KERNEL_MODULES := \
    virtio_blk.ko \
    virtio_console.ko \
    virtio_pci.ko \
    virtio_pci_legacy_dev.ko \
    virtio_pci_modern_dev.ko \
    vmw_vsock_virtio_transport.ko \
```

这些模块在第一阶段 init 过程中、甚至在挂载系统分区之前就被加载，因为它们提供了访问磁盘所需的虚拟硬件驱动程序。

---
## 65.12 进阶：HAL 定制

### 65.12.1 Android 中的 HAL 架构

硬件抽象层（Hardware Abstraction Layer, HAL）位于 Android 框架与 Linux 内核之间，为硬件访问提供稳定的接口：

```mermaid
graph TD
    subgraph "Application Framework"
        A["System Services (Java)"]
    end

    subgraph "HAL Layer"
        B["AIDL HAL Interface (.aidl)"]
        C["HAL Implementation (C++)"]
    end

    subgraph "Kernel"
        D["Device Drivers"]
    end

    A -->|Binder IPC| B
    B --> C
    C -->|ioctl / sysfs| D

    style B fill:#fff3e0
```

现代 Android 使用 AIDL HAL（取代了较旧的 HIDL HAL）。HAL 接口定义在以下位置：

```
hardware/interfaces/
```

该目录包含音频、摄像头、传感器、健康、图形以及数十个其他硬件子系统的 AIDL 定义。

Goldfish 模拟器在以下位置提供了自己的 HAL 实现：

```
device/generic/goldfish/hals/
    audio/        # Audio HAL
    camera/       # Camera HAL
    fingerprint/  # Fingerprint HAL
    gnss/         # GNSS (GPS) HAL
    gralloc/      # Graphics buffer allocation
    hwc3/         # Hardware Composer 3
    radio/        # Telephony radio HAL
    sensors/      # Sensors HAL
```

### 65.12.2 创建自定义 AIDL HAL

让我们为一个假设的「书灯（book light）」硬件功能创建一个自定义 HAL。这演示了 HAL 的完整生命周期：接口定义、默认实现、init 服务、SELinux 策略和 VINTF 清单条目。

**目录结构：**

```
device/AospBook/bookphone/hal/booklight/
    Android.bp
    aidl/
        com/aospbook/hardware/light/
            IBookLight.aidl
            BookLightState.aidl
    default/
        Android.bp
        BookLight.cpp
        BookLight.h
        booklight-default.rc
        booklight-default.xml
```

### 65.12.3 定义 AIDL 接口

**IBookLight.aidl：**

```java
// device/AospBook/bookphone/hal/booklight/aidl/com/aospbook/hardware/light/IBookLight.aidl
package com.aospbook.hardware.light;

import com.aospbook.hardware.light.BookLightState;

/**
 * HAL interface for the AospBook reading light.
 *
 * This is a custom AIDL HAL that demonstrates how to define
 * and implement a hardware abstraction layer.
 */
@VintfStability
interface IBookLight {
    /**
     * Get the current light state.
     */
    BookLightState getState();

    /**
     * Set the light brightness (0-255).
     */
    void setBrightness(int brightness);

    /**
     * Set the color temperature in Kelvin (2700-6500).
     */
    void setColorTemperature(int kelvin);

    /**
     * Enable or disable the reading light.
     */
    void setEnabled(boolean enabled);

    /**
     * Get the supported color temperature range.
     * Returns [min, max] in Kelvin.
     */
    int[] getSupportedTemperatureRange();
}
```

**BookLightState.aidl：**

```java
// device/AospBook/bookphone/hal/booklight/aidl/com/aospbook/hardware/light/BookLightState.aidl
package com.aospbook.hardware.light;

/**
 * Parcelable representing the current state of the book light.
 */
@VintfStability
parcelable BookLightState {
    boolean enabled;
    int brightness;           // 0-255
    int colorTemperature;     // Kelvin (2700-6500)
}
```

**AIDL 库的 Android.bp：**

```json
// device/AospBook/bookphone/hal/booklight/Android.bp

aidl_interface {
    name: "com.aospbook.hardware.light",
    vendor_available: true,
    srcs: ["aidl/com/aospbook/hardware/light/*.aidl"],
    stability: "vintf",
    backend: {
        cpp: {
            enabled: true,
        },
        java: {
            enabled: true,
            sdk_version: "module_current",
        },
        ndk: {
            enabled: true,
        },
    },
    versions: ["1"],
}
```

### 65.12.4 实现默认 HAL

**BookLight.h：**

```cpp
// device/AospBook/bookphone/hal/booklight/default/BookLight.h
#pragma once

#include <aidl/com/aospbook/hardware/light/BnBookLight.h>
#include <aidl/com/aospbook/hardware/light/BookLightState.h>

namespace aidl::com::aospbook::hardware::light {

/**
 * Default implementation of the BookLight HAL.
 *
 * For the emulator, this is a software-only implementation that
 * stores state in memory. On a real device, this would interface
 * with kernel drivers via sysfs or ioctl.
 */
class BookLight : public BnBookLight {
public:
    BookLight();

    ndk::ScopedAStatus getState(BookLightState* _aidl_return) override;
    ndk::ScopedAStatus setBrightness(int32_t brightness) override;
    ndk::ScopedAStatus setColorTemperature(int32_t kelvin) override;
    ndk::ScopedAStatus setEnabled(bool enabled) override;
    ndk::ScopedAStatus getSupportedTemperatureRange(
        std::vector<int32_t>* _aidl_return) override;

private:
    std::mutex mLock;
    BookLightState mState;

    static constexpr int32_t kMinTemperature = 2700;
    static constexpr int32_t kMaxTemperature = 6500;
    static constexpr int32_t kDefaultTemperature = 4000;
    static constexpr int32_t kMaxBrightness = 255;
};

}  // namespace aidl::com::aospbook::hardware::light
```

**BookLight.cpp：**

```cpp
// device/AospBook/bookphone/hal/booklight/default/BookLight.cpp
#include "BookLight.h"

#include <android-base/logging.h>

namespace aidl::com::aospbook::hardware::light {

BookLight::BookLight() {
    mState.enabled = false;
    mState.brightness = 0;
    mState.colorTemperature = kDefaultTemperature;
    LOG(INFO) << "BookLight HAL initialized";
}

ndk::ScopedAStatus BookLight::getState(BookLightState* _aidl_return) {
    std::lock_guard<std::mutex> lock(mLock);
    *_aidl_return = mState;
    return ndk::ScopedAStatus::ok();
}

ndk::ScopedAStatus BookLight::setBrightness(int32_t brightness) {
    if (brightness < 0 || brightness > kMaxBrightness) {
        return ndk::ScopedAStatus::fromExceptionCode(
            EX_ILLEGAL_ARGUMENT);
    }

    std::lock_guard<std::mutex> lock(mLock);
    mState.brightness = brightness;
    LOG(DEBUG) << "BookLight brightness set to " << brightness;

    // On a real device, write to hardware:
    // write_to_sysfs("/sys/class/leds/booklight/brightness", brightness);

    return ndk::ScopedAStatus::ok();
}

ndk::ScopedAStatus BookLight::setColorTemperature(int32_t kelvin) {
    if (kelvin < kMinTemperature || kelvin > kMaxTemperature) {
        return ndk::ScopedAStatus::fromExceptionCode(
            EX_ILLEGAL_ARGUMENT);
    }

    std::lock_guard<std::mutex> lock(mLock);
    mState.colorTemperature = kelvin;
    LOG(DEBUG) << "BookLight color temperature set to " << kelvin << "K";

    // On a real device, write to hardware:
    // write_to_sysfs("/sys/class/leds/booklight/color_temp", kelvin);

    return ndk::ScopedAStatus::ok();
}

ndk::ScopedAStatus BookLight::setEnabled(bool enabled) {
    std::lock_guard<std::mutex> lock(mLock);
    mState.enabled = enabled;
    LOG(DEBUG) << "BookLight " << (enabled ? "enabled" : "disabled");

    // On a real device:
    // write_to_sysfs("/sys/class/leds/booklight/enable", enabled ? 1 : 0);

    return ndk::ScopedAStatus::ok();
}

ndk::ScopedAStatus BookLight::getSupportedTemperatureRange(
        std::vector<int32_t>* _aidl_return) {
    _aidl_return->clear();
    _aidl_return->push_back(kMinTemperature);
    _aidl_return->push_back(kMaxTemperature);
    return ndk::ScopedAStatus::ok();
}

}  // namespace aidl::com::aospbook::hardware::light
```

**服务主入口（main）：**

```cpp
// device/AospBook/bookphone/hal/booklight/default/service.cpp
#include "BookLight.h"

#include <android-base/logging.h>
#include <android/binder_manager.h>
#include <android/binder_process.h>

using aidl::com::aospbook::hardware::light::BookLight;

int main() {
    // Configure logging
    android::base::SetDefaultTag("booklight-hal");
    android::base::SetMinimumLogSeverity(android::base::DEBUG);

    LOG(INFO) << "BookLight HAL service starting";

    // Start the binder thread pool
    ABinderProcess_setThreadPoolMaxThreadCount(0);

    // Create the HAL instance
    std::shared_ptr<BookLight> bookLight =
        ndk::SharedRefBase::make<BookLight>();

    // Register with the service manager
    const std::string instance =
        std::string() + BookLight::descriptor + "/default";
    binder_status_t status = AServiceManager_addService(
        bookLight->asBinder().get(), instance.c_str());

    CHECK_EQ(status, STATUS_OK)
        << "Failed to register BookLight HAL service";

    LOG(INFO) << "BookLight HAL service registered: " << instance;

    // Join the binder thread pool (blocks forever)
    ABinderProcess_joinThreadPool();

    // Should never reach here
    LOG(FATAL) << "BookLight HAL service died unexpectedly";
    return EXIT_FAILURE;
}
```

**默认实现的 Android.bp：**

```json
// device/AospBook/bookphone/hal/booklight/default/Android.bp

cc_binary {
    name: "com.aospbook.hardware.light-service",
    relative_install_path: "hw",
    vendor: true,

    srcs: [
        "BookLight.cpp",
        "service.cpp",
    ],

    shared_libs: [
        "libbase",
        "libbinder_ndk",
        "liblog",
        "com.aospbook.hardware.light-V1-ndk",
    ],

    init_rc: ["booklight-default.rc"],
    vintf_fragments: ["booklight-default.xml"],
}
```

### 65.12.5 Init 服务配置

**booklight-default.rc：**

```
# device/AospBook/bookphone/hal/booklight/default/booklight-default.rc
service vendor.booklight-default /vendor/bin/hw/com.aospbook.hardware.light-service
    class hal
    user system
    group system
    capabilities SYS_NICE
```

### 65.12.6 VINTF 清单片段

VINTF（供应商接口）清单声明了该设备提供的 HAL 接口：

**booklight-default.xml：**

```xml
<!-- device/AospBook/bookphone/hal/booklight/default/booklight-default.xml -->
<manifest version="1.0" type="device">
    <hal format="aidl">
        <name>com.aospbook.hardware.light</name>
        <version>1</version>
        <interface>
            <name>IBookLight</name>
            <instance>default</instance>
        </interface>
    </hal>
</manifest>
```

### 65.12.7 HAL 的 SELinux 策略

```
# device/AospBook/bookphone/sepolicy/vendor/booklight.te

# Define the HAL domain
type hal_booklight_default, domain;
type hal_booklight_default_exec, exec_type, vendor_file_type, file_type;

# Allow init to start the HAL service
init_daemon_domain(hal_booklight_default)

# Allow the HAL to register with hwservicemanager
hal_server_domain(hal_booklight_default, hal_booklight)

# Allow the HAL to use binder
binder_use(hal_booklight_default)

# Allow system_server to find and call the HAL
binder_call(system_server, hal_booklight_default)
allow system_server hal_booklight_service:service_manager find;

# HwBinder access
hwbinder_use(hal_booklight_default)
```

添加文件上下文：

```
# device/AospBook/bookphone/sepolicy/vendor/file_contexts
/vendor/bin/hw/com\.aospbook\.hardware\.light-service    u:object_r:hal_booklight_default_exec:s0
```

### 65.12.8 将 HAL 加入构建

```makefile
# In device.mk
PRODUCT_PACKAGES += \
    com.aospbook.hardware.light-service
```

### 65.12.9 测试 HAL

```bash
# After booting, verify the HAL service is running:
adb shell ps -A | grep booklight
# Expected: vendor.booklight-default

# Check the VINTF manifest:
adb shell cat /vendor/etc/vintf/manifest.xml | grep booklight

# Test the HAL service using the AIDL test client or via a framework service
# that calls the HAL.

# Check service registration:
adb shell service list | grep booklight
```

### 65.12.10 修改现有 HAL

除了从头创建新 HAL，您可能还想修改现有 HAL。例如，为模拟器定制传感器 HAL：

现有的传感器 HAL 位于：

```
device/generic/goldfish/hals/sensors/
    Android.bp
    entry.cpp               # HAL entry point
    multihal_sensors.cpp    # Multi-HAL sensors implementation
    multihal_sensors_epoll.cpp
    multihal_sensors_qemu.cpp
    sensor_list.cpp         # List of available sensors
    sensor_list.h
```

要添加自定义传感器（例如「阅读姿势」传感器）：

```cpp
// Add to device/generic/goldfish/hals/sensors/sensor_list.cpp
// (or create a new file for your custom sensor)

namespace {

constexpr SensorInfo kCustomSensors[] = {
    {
        .sensorHandle = 100,
        .name = "AospBook Reading Posture Sensor",
        .vendor = "AospBook",
        .version = 1,
        .type = SensorType::ADDITIONAL_INFO,
        .typeAsString = "com.aospbook.sensor.reading_posture",
        .maxRange = 1.0f,
        .resolution = 0.1f,
        .power = 0.001f,  // mA
        .minDelay = 100000,  // microseconds (10 Hz)
        .maxDelay = 1000000,
        .fifoReservedEventCount = 0,
        .fifoMaxEventCount = 0,
        .requiredPermission = "",
        .flags = SensorFlagBits::ON_CHANGE_MODE,
    },
};

}  // namespace
```

### 65.12.11 使用 VTS 测试 HAL

供应商测试套件（Vendor Test Suite, VTS）验证 HAL 实现是否符合其接口约定：

```bash
# Build VTS tests
m VtsHalBookLightTargetTest

# Run on the device
adb push out/target/product/bookdevice/data/nativetest64/VtsHalBookLightTargetTest \
    /data/local/tmp/
adb shell /data/local/tmp/VtsHalBookLightTargetTest
```

### 65.12.12 完整的 HAL 架构

```mermaid
graph TD
    subgraph "Framework (Java)"
        A["BookLightManager"] -->|Binder| B["BookLightService"]
    end

    subgraph "HAL Interface"
        C["IBookLight.aidl"]
    end

    subgraph "HAL Implementation (C++)"
        D["BookLight.cpp"] -->|Registered via| E["AServiceManager"]
    end

    subgraph "Kernel"
        F["/sys/class/leds/booklight/"]
        G["LED driver"]
    end

    subgraph "Build System"
        H["Android.bp (AIDL)"]
        I["Android.bp (impl)"]
        J["init.rc"]
        K["VINTF manifest"]
        L["SELinux policy"]
    end

    B -->|Binder IPC| C
    C --> D
    D -->|sysfs write| F
    F --> G

    H --> C
    I --> D
    J -->|starts| D
    K -->|declares| C
    L -->|allows| D

    style C fill:#fff3e0
    style D fill:#e1f5fe
```

---
## 65.13 综合运用

### 65.13.1 完整构建流程

以下是构建、测试并打包 AospBook ROM 的完整步骤：

```bash
#!/bin/bash
# build_aospbook.sh -- Complete build script for AospBook ROM

set -euo pipefail

AOSP_ROOT=~/aosp
PRODUCT=bookphone
VARIANT=userdebug
RELEASE=trunk_staging

echo "=== Building AospBook ROM ==="
echo "Product: $PRODUCT"
echo "Variant: $VARIANT"
echo "Date: $(date)"
echo ""

# Step 1: Initialize environment
cd "$AOSP_ROOT"
source build/envsetup.sh

# Step 2: Select target
lunch "${PRODUCT}-${RELEASE}-${VARIANT}"

# Step 3: Clean (optional, for release builds)
# make clean

# Step 4: Build
echo "[BUILD] Starting full build..."
time m -j$(nproc) 2>&1 | tee build.log

# Step 5: Verify output
echo ""
echo "[VERIFY] Checking build output..."
OUT_DIR="$ANDROID_PRODUCT_OUT"

for img in boot.img vendor_boot.img super.img system.img vendor.img product.img; do
    if [ -f "$OUT_DIR/$img" ]; then
        size=$(du -sh "$OUT_DIR/$img" | cut -f1)
        echo "  OK: $img ($size)"
    else
        echo "  MISSING: $img"
    fi
done

# Step 6: Check for our custom content
echo ""
echo "[VERIFY] Checking custom content..."

if [ -d "$OUT_DIR/product/app/BookSampleApp" ]; then
    echo "  OK: BookSampleApp installed"
fi

if [ -d "$OUT_DIR/product/app/BookReader" ]; then
    echo "  OK: BookReader prebuilt installed"
fi

if [ -f "$OUT_DIR/product/media/bootanimation.zip" ]; then
    echo "  OK: Custom boot animation installed"
fi

if [ -d "$OUT_DIR/product/overlay/BookFrameworkOverlay" ]; then
    echo "  OK: Framework overlay installed"
fi

if [ -d "$OUT_DIR/product/overlay/BookSystemUIOverlay" ]; then
    echo "  OK: SystemUI overlay installed"
fi

echo ""
echo "[BUILD] Complete!"
echo "Output directory: $OUT_DIR"
echo ""
echo "To launch the emulator:"
echo "  emulator"
echo ""
echo "To generate OTA package:"
echo "  m dist"
```

### 65.13.2 测试清单

构建完成后，系统地验证每一项定制内容：

```bash
#!/bin/bash
# test_aospbook.sh -- Verify AospBook ROM on running emulator

echo "=== AospBook ROM Verification ==="
echo ""

# 1. Check build identity
echo "--- Build Identity ---"
adb shell getprop ro.build.display.id
adb shell getprop ro.product.brand
adb shell getprop ro.product.model
adb shell getprop ro.product.device
adb shell getprop ro.aospbook.version

# 2. Check custom properties
echo ""
echo "--- Custom Properties ---"
adb shell getprop ro.aospbook.features.dark_mode_default
adb shell getprop ro.aospbook.features.custom_qs

# 3. Check installed apps
echo ""
echo "--- Custom Apps ---"
adb shell pm list packages | grep aospbook
adb shell pm path com.aospbook.sample 2>/dev/null && echo "  BookSampleApp: OK" || echo "  BookSampleApp: MISSING"

# 4. Check overlays
echo ""
echo "--- RRO Overlays ---"
adb shell cmd overlay list | grep -A1 aospbook

# 5. Check custom service
echo ""
echo "--- Custom Service ---"
adb shell service list | grep aospbook && echo "  BookService: OK" || echo "  BookService: NOT FOUND"

# 6. Check boot animation
echo ""
echo "--- Boot Animation ---"
adb shell ls -la /product/media/bootanimation.zip 2>/dev/null && echo "  Custom boot animation: OK" || echo "  Custom boot animation: MISSING"

# 7. Check SELinux
echo ""
echo "--- SELinux ---"
adb shell getenforce

# 8. Check for SELinux denials related to our code
echo ""
echo "--- SELinux Denials (our code) ---"
adb logcat -d | grep "avc: denied" | grep -i "aospbook\|book" | tail -5
if [ $? -ne 0 ]; then
    echo "  No denials found (good!)"
fi

# 9. Check HAL (if implemented)
echo ""
echo "--- Custom HAL ---"
adb shell ps -A | grep booklight && echo "  BookLight HAL: RUNNING" || echo "  BookLight HAL: NOT RUNNING"

echo ""
echo "=== Verification Complete ==="
```

### 65.13.3 发布构建流水线

```mermaid
graph TD
    A["Source Code"] --> B["lunch bookphone-...-user"]
    B --> C["m dist"]
    C --> D["target_files.zip"]
    D --> E["sign_target_files_apks.py"]
    E --> F["signed_target_files.zip"]
    F --> G["ota_from_target_files.py"]
    F --> H["img_from_target_files.py"]
    G --> I["OTA update package"]
    H --> J["Flashable image package"]

    I --> K["SHA256 checksums"]
    J --> K
    K --> L["Distribution server"]

    style A fill:#e1f5fe
    style I fill:#e8f5e9
    style J fill:#e8f5e9
    style L fill:#fff3e0
```

### 65.13.4 常见陷阱与解决方案

| 常见陷阱 | 症状 | 解决方案 |
|---------|------|----------|
| 忘记将模块添加到 `PRODUCT_PACKAGES` | 应用/HAL 未出现在镜像中 | 在 `device.mk` 中添加 |
| 签名密钥错误 | 应用安装失败 | 将 `certificate` 与 `sharedUserId` 匹配 |
| 缺少 SELinux 策略 | 服务崩溃，logcat 中出现 `avc: denied` | 添加 `.te` 规则，运行 `audit2allow` |
| 缺少 VINTF 清单 | 框架发现不了 HAL | 在 `Android.bp` 中添加 `vintf_fragments` |
| 遮罩层（Overlay）目标包错误 | 资源未被覆盖 | 检查 manifest 中的 `android:targetPackage` |
| 遮罩层（Overlay）不是静态的 | 用户可以禁用遮罩层 | 设置 `android:isStatic="true"` |
| 缺少 Soong 命名空间 | 构建时找不到模块 | 将路径添加到 `PRODUCT_SOONG_NAMESPACES` |
| 循环依赖 | 构建错误 | 重新组织模块依赖关系 |
| 分支切换后 ccache 未命中 | 重建变慢 | 这是正常现象，ccache 会重新填充 |
| 在发布构建中使用测试密钥 | 安全漏洞 | 生成并使用发布密钥 |

### 65.13.5 在 AOSP 更新中维护你的 ROM

维护自定义 ROM 的最大挑战之一是跟上上游 AOSP 的变化。以下是一些策略：

1. **尽量减少框架修改。** 尽可能使用 RRO 和遮罩层（Overlay）来代替修改框架源码。遮罩层（Overlay）可以干净地通过 AOSP 重构。

2. **保持设备树变更隔离。** `device/AospBook/bookphone/` 下的所有文件都是你自己的，永远不会与上游冲突。

3. **使用 `repo` 主题分支。** 对于框架修改，为每个特性维护一个主题分支：

    ```bash
    # Create a topic branch for your framework change
    cd frameworks/base
    repo start aospbook-dark-mode .
    # Make changes, commit
    git add -A && git commit -m "AospBook: default dark mode"
    ```

4. **定期重构。** 同步到最新的 AOSP 并重构你的主题分支：

    ```bash
    repo sync -j$(nproc)
    repo rebase
    # Resolve any conflicts
    ```

5. **记录每一项框架修改。** 维护一份变更日志，将每次框架修改映射到业务原因，这样在重构时就能知道需要迁移哪些变更。

### 65.13.6 最终目录列表

以下是 AospBook ROM 设备配置的完整目录树：

```
device/AospBook/bookphone/
|-- AndroidProducts.mk
|-- BoardConfig.mk
|-- bookphone.mk
|-- device.mk
|-- apps/
|   |-- BookSampleApp/
|   |   |-- Android.bp
|   |   |-- AndroidManifest.xml
|   |   |-- res/
|   |   |   |-- layout/activity_main.xml
|   |   |   |-- values/strings.xml
|   |   |   +-- mipmap-xxxhdpi/ic_launcher.png
|   |   +-- src/com/aospbook/sample/MainActivity.java
|   +-- prebuilt/BookReader/
|       |-- Android.bp
|       +-- BookReader.apk
|-- bootanimation/
|   |-- desc.txt
|   |-- bootanimation.zip
|   |-- part0/
|   |   |-- 00000.png ... 00029.png
|   +-- part1/
|       |-- 00000.png ... 00059.png
|-- hal/booklight/
|   |-- Android.bp
|   |-- aidl/com/aospbook/hardware/light/
|   |   |-- IBookLight.aidl
|   |   +-- BookLightState.aidl
|   +-- default/
|       |-- Android.bp
|       |-- BookLight.cpp
|       |-- BookLight.h
|       |-- service.cpp
|       |-- booklight-default.rc
|       +-- booklight-default.xml
|-- keys/
|   |-- releasekey.pk8
|   |-- releasekey.x509.pem
|   |-- platform.pk8
|   |-- platform.x509.pem
|   |-- shared.pk8
|   |-- shared.x509.pem
|   |-- media.pk8
|   +-- media.x509.pem
|-- overlay/
|   |-- BookFrameworkOverlay/
|   |   |-- Android.bp
|   |   |-- AndroidManifest.xml
|   |   +-- res/values/config.xml
|   +-- BookSystemUIOverlay/
|       |-- Android.bp
|       |-- AndroidManifest.xml
|       +-- res/values/
|           |-- config.xml
|           |-- dimens.xml
|           +-- colors.xml
|-- permissions/
|   +-- privapp-permissions-bookphone.xml
|-- sepolicy/vendor/
|   |-- booklight.te
|   |-- bookservice.te
|   |-- file_contexts
|   |-- service.te
|   +-- service_contexts
+-- services/BookService/
    |-- Android.bp
    |-- aidl/com/aospbook/service/IBookService.aidl
    +-- src/com/aospbook/service/
        |-- BookService.java
        |-- BookServiceManager.java
        +-- BookSystemService.java
```

---
## 65.14 案例研究：MaruOS 作为一款聚合自定义 ROM

前面十三个章节构建了一个通用的「自定义 ROM」——一个 AOSP 的复刻，包含定制应用、框架调整、品牌化的 SystemUI、自定义内核以及发布/分发流程。为了展示这个模板在实际中能延伸到何种程度，我们来看看 **MaruOS**（<https://github.com/maruos>），一款开源的自定义 ROM，其明确目标是 *"你的手机就是你的 PC"* —— *"出门在外时，Maru 是你的手机；在办公桌前时，Maru 就是你的桌面。"* 将支持的 Pixel 或 HTC 10 通过 USB-C/HDMI 连接到显示器，会在外部显示器上启动一个完整的 Debian GNU/Linux 桌面会话，而手机屏幕则继续运行原生 Android。同一个内核，同一个设备，同时运行两个互相可见的操作系统。

![MaruOS：一部手机同时驱动移动端 Android 界面和连接显示器上的 Debian 桌面](https://maruos.com/assets/img/hero.598c5250.jpg)

MaruOS 并非典型的自定义 ROM，它的有趣之处恰恰在于它偏离了本章其余部分所阐述的模板。它是一个有用的章节尾声案例：展示了一个非典型但已投入生产的实例，说明了 AOSP 叠加层模型实际上为自定义 ROM 作者留下了多大的 *空间*。

### 65.14.1 为什么 MaruOS 是一款不寻常的自定义 ROM

一个典型的自定义 ROM（LineageOS、GrapheneOS、/e/OS、ParanoidAndroid）保持 AOSP 的外形不变，而改变 *内容*：不同的 APK、不同的框架默认值、不同的 SystemUI、不同的安全姿态、不同的内核加固。用户所体验的运行时模型仍然是 zygote → activities → SystemUI → home launcher。

MaruOS 在手机端保持该模型不变，但在此之上叠加了 *第二个* 运行时模型：一个运行在 LXC 容器内的 Debian 系统，由 Android 端按需启动，拥有自己的 X11 桌面环境、自己的包管理器以及自己的启动/登录流程。README 明确说明了这一点：

> *"它使用轻量级 OS 虚拟化（容器）按需启动虚拟系统"* —— `maruos/maruos` README。

因此，除了普通 ROM 所携带的自定义内容（设备仓库、vendor blob、品牌应用）之外，MaruOS 还提供了：

- 一个 LXC 容器管理守护进程及配套的 Android 端服务。
- 一个「Perspective（视角）」层，用于桥接 Android 的显示、输入和音频管道到容器，使容器能够在外部屏幕上呈现一个连贯的桌面。
- 一个独立于 AOSP 构建的 Debian 容器镜像构建管道。
- 一个设备接入钩子，用于决定何时启动容器以及将桌面放在哪个显示器上。
- 新的 SELinux 策略，防止容器的 Linux 进程破坏 Android 的域模型。

支持的设备列表特意很窄——近期的复刻追踪了几款 Pixel 和 HTC 10，设备仓库从 LineageOS 复刻而来，因此硬件支持层是借用的而非从头维护。当前支持的设备集见 `maruos/manifest`；支持的设备在 maru-0.x 版本中有所变化。

整个组织的许可证是 Apache-2.0，与 AOSP 本身一致。

### 65.14.2 双环境模型

概念架构是本案例研究中最重要的一个图。两个环境共享 Linux 内核；内核以上的一切都是各自独立的。

MaruOS 双环境运行时架构。

```mermaid
flowchart TB
    subgraph Kernel["Single Linux kernel (Android-flavoured)"]
        K["Linux + Android kernel patches<br/>cgroups, namespaces, binder, ashmem, evdev"]
    end
    subgraph Android["Android user space (zygote + system_server)"]
        ZY["zygote"]
        SS["system_server"]
        UI["Phone SystemUI<br/>(internal display)"]
        BR["Maru bridge daemon<br/>(perspective/)"]
    end
    subgraph Container["LXC container (Debian rootfs)"]
        INIT["systemd / sysvinit"]
        X["X.org / Xfce desktop"]
        APPS["Debian apps<br/>apt-installed"]
    end
    subgraph IO["External I/O"]
        DISP["External display<br/>USB-C / HDMI"]
        KBD["BT / USB keyboard + mouse"]
    end

    K --> ZY
    K --> SS
    K --> INIT
    SS --> UI
    SS --> BR
    BR -.->|"start / stop"| INIT
    INIT --> X
    X --> APPS
    BR -.->|"display attach event"| DISP
    X --> DISP
    KBD --> K
    K -.->|"/dev/input/event* (evdev)"| SS
    K -.->|"/dev/input/event* (evdev)"| X
    BR -.->|"routes ownership via EVIOCGRAB"| K
```

值得指出的三个架构要点：

1. **一个内核。** Android 和 Debian 共享 `/proc/version`。容器通过命名空间 PID、挂载点、网络、IPC 和用户 ID 来运行；它不会启动自己的内核镜像。这是 LXC 的权衡——相比 VM 开销极低，但无法防御利用内核漏洞跨越容器边界。
2. **Maru 桥接守护进程驻留在 Android 端。** 它作为普通的 Android 进程（在原生 C/C++ 之上的 Java/JNI）运行在 AOSP 用户空间内，监听显示接入事件，并使用普通的 Linux API 来启动 LXC 容器。它不是容器内的代码；容器只知道它已被启动。
3. **两个显示器，两个所有者。** 手机屏幕继续在内部显示器上渲染 Android 的 SystemUI。外部显示器 *并非* 运行另一个 Android 界面——它是一个呈现表面，`SurfaceFlinger` 通过 mflinger（65.14.8）将其交给 Linux 端，因此用户在显示器上看到的内容完全由 X.org 和容器的桌面环境（Xfce 或 Debian 镜像配置的其他环境）渲染。在桌面运行时，用户的手机始终运行着原生 Android。

这与内置在原生 Android 中的「桌面模式」功能（Samsung DeX、Android 12+ 的外部显示器窗口化）有本质区别。那些只维持一个 Android 运行时；而 MaruOS 在同一个内核上运行两个操作系统。

### 65.14.3 LXC 的内核配置

LXC 是 MaruOS 能够在无需第二个内核的情况下将 Debian rootfs 与 Android 并排运行的机制，但它依赖的 Linux 内核特性通常会被原生 Android 内核禁用。基于 LXC 构建的自定义 ROM 必须首先确保其提供的内核镜像中包含这些特性。

Maru 运行的非特权 LXC 容器所需的内核特性：

| 特性 | 内核配置 | MaruOS 需要它的原因 |
|------|----------|---------------------|
| 用户命名空间 | `CONFIG_USER_NS=y` | 将容器内的「root」UID 映射到宿主机上一个高编号的非特权 UID；是非特权 LXC 的基础 |
| PID 命名空间 | `CONFIG_PID_NS=y` | 允许容器内的 init 将自身视为 PID 1，而非宿主机的 init |
| 挂载命名空间 | `CONFIG_NAMESPACES=y`（隐含挂载 NS）| 每个容器拥有独立的 `/proc`、`/sys` 和根文件系统视图 |
| 网络命名空间 | `CONFIG_NET_NS=y` | 每个容器拥有独立的网络栈 |
| UTS 命名空间 | `CONFIG_UTS_NS=y` | 每个容器拥有独立的主机名 |
| IPC 命名空间 | `CONFIG_IPC_NS=y` | 每个容器拥有独立的 System V IPC 和 POSIX 消息队列 |
| Cgroups | `CONFIG_CGROUPS=y` 并包含 memory, cpu, devices, freezer 子系统 | 容器内的资源统计与限制 |
| Seccomp | `CONFIG_SECCOMP_FILTER=y` | 允许 LXC 限制容器可使用的系统调用 |
| uinput（可选） | `CONFIG_INPUT_UINPUT=y` | 当某个事件需要跨显示器重新缩放时，输入桥接使用的合成注入路径（65.14.9）；对于每个设备直接路由到某一侧的常见情况则不需要 |
| 可选 overlay FS | `CONFIG_OVERLAY_FS=y` | 层叠式容器 rootfs，无需完整副本 |

关键在于 `CONFIG_USER_NS`。Android 的内核团队在生产内核中历来禁用该选项，因为用户命名空间一直是 Linux 各版本中 CVE 的反复来源——命名空间内的权限边界比标准的 root-vs-non-root 分割更难保持紧密，而 Android 的安全姿态是在平台自身不需要时移除攻击面。LineageOS 的设备内核通常继承该默认值。MaruOS 为了运行 LXC，必须在其内核构建中将 `CONFIG_USER_NS` 重新设为 `y`，明知这会额外增加攻击面。

表中的其他特性在 Android 内核中通常已经启用：Android 的 Activity Manager 使用 cgroups（memory, freezer），低内存杀手使用 cgroup v2 内存控制器，seccomp 过滤器是 Android 沙盒所必需的，而命名空间是现代 Linux 内核默认配置的一部分。因此 Maru 所需的内核定制比表面看起来更窄：启用 `CONFIG_USER_NS`，确认其余命名空间和 cgroup 控制器已开启，可选地启用 `CONFIG_INPUT_UINPUT`（如果需要 65.14.9 中的合成注入输入路径），然后重新编译。

这就是为什么 Maru 设备构建会从自己的 `device_*` 仓库拉取 Maru 修改过的内核，而不是直接重用 LineageOS 的内核。65.11 节涵盖了 MaruOS 所遵循的一般内核定制工作流程：一个 defconfig 片段，用于切换所需选项，叠加在设备基础 defconfig 之上，然后重新编译引导镜像以与系统镜像一起刷写。

权衡是显而易见的。启用 `CONFIG_USER_NS` 打开了原生 AOSP 有意关闭的攻击面。对于 Maru 来说，这是聚合模型所接受的成本。对于任何考虑基于 LXC 或命名空间扩展的自定义 ROM，应有意做出选择，并写下威胁模型——没有这个标志就无法获得非特权 LXC，而没有不扩大内核攻击面就能翻转这个标志的方法。

### 65.14.4 仓库拓扑

MaruOS 的代码分布在 `maruos/` 组织下的多个仓库中。理解拓扑结构有助于读者在无需猜测的情况下浏览源代码。

MaruOS 在 `maru-0.7` 分支上的仓库依赖关系图。

```mermaid
graph LR
    subgraph Org["github.com/maruos"]
        MANIFEST["manifest<br/>repo manifest (XML)"]
        MAIN["maruos<br/>root project + docs"]
        VENDOR["vendor_maruos<br/>hardware-agnostic overlay"]
        BLUE["blueprints<br/>Debian container builder"]
        DEV1["device_*<br/>per-device repos<br/>(LineageOS forks)"]
    end
    subgraph Upstream["Upstream sources"]
        AOSP["AOSP source<br/>(LineageOS-mirrored)"]
        LIN["LineageOS HAL<br/>+ device trees"]
        DEB["Debian apt<br/>(rootfs packages)"]
    end

    MANIFEST -->|"declares projects"| AOSP
    MANIFEST -->|"declares projects"| LIN
    MANIFEST -->|"includes"| VENDOR
    MANIFEST -->|"includes"| DEV1
    BLUE -->|"pulls packages"| DEB
    BLUE -->|"produces rootfs"| VENDOR
    VENDOR -->|"installs"| MAIN
```

各仓库一览（除非注明，均使用 `maru-0.7` 分支）：

- **`maruos/manifest`** —— `repo` 清单。`maru-0.7` 分支声明了 Maru 树包含的每个 `<project>`。启动命令：
  `repo init -u https://github.com/maruos/manifest.git -b maru-0.7`。
- **`maruos/maruos`** —— 项目根目录：README、文档、顶层脚本，指导用户使用系统的其余部分。Apache-2.0 许可。
- **`maruos/vendor_maruos`** —— 与硬件无关的叠加层。这是 Maru 特有的 Java/C++/Makefile 工作所在之处。约 50% C++、25% Makefile、15% shell、10% C。
- **`maruos/blueprints`** —— 一个独立的、基于 Shell 的构建管道，用于生成容器将运行的 Debian rootfs。插件驱动，以 `blueprint/debian` 作为规范实现。
- **`maruos/device_<vendor>_<device>`** —— 从 LineageOS 复刻而来的每设备仓库。这些仓库提供 HAL 实现、传感器配置、vendor blob、引导镜像配置等。Maru 不会重写这些，而是追踪 Lineage 的工作。

仓库拓扑本身就是一个教训。「Maru 特性」位于 `vendor_maruos` 和 `blueprints` 中。「Android 特性」位于上游的 AOSP/Lineage 中。「设备特性」则委托给复刻的 LineageOS 设备仓库。每一层都可以按自己的节奏演进。

### 65.14.5 vendor_maruos 叠加层的解剖

`vendor_maruos` 树是 MaruOS 设计选择最清晰的体现。顶层布局（在 GitHub 仓库的 `maru-0.7` 分支上可见）：

```
vendor_maruos/
├── Android.bp
├── Android.mk
├── BoardConfigVendor.mk
├── LICENSE
├── README.md
├── container/                       -- Android-side LXC management
├── device-maru.mk                   -- Device-agnostic product definition
├── include/perspective/             -- Headers for the perspective layer
├── init.maru.rc                     -- Maru init service definitions
├── maru_build.mk                    -- Maru-specific build glue
├── mlogwrapper/                     -- Maru log wrapper utility
├── overlay/                         -- AOSP resource overlays
├── overrides/                       -- Build-time file overrides
├── perspective/                     -- The Android↔container bridge
├── prebuilts/                       -- Pre-built binaries
├── privapp-permissions-maru.xml     -- Privileged permission grants
├── scripts/                         -- Build/setup helper scripts
└── sepolicy/                        -- Maru SELinux policy
```

每个目录在聚合故事中都有特定的角色。按依赖顺序遍历它们，会使整体设计比按字母顺序更清晰：

**`perspective/`** 是概念核心。名称暗示了抽象：设备有多个「视角」（手机屏幕、桌面屏幕，可能还有仅耳机模式），Maru 的工作就是在它们之间切换。此目录中的 C++ + Java 混合体是守护进程，负责监视显示事件、决定用户何时处于「桌面视角」活跃状态，并编排以下所有内容。

**`container/`** 包含 LXC 集成：围绕 `lxc-start` 的生命周期封装、rootfs 挂载逻辑、cgroup 设置、将宿主机资源暴露给容器的绑定挂载，以及关闭路径。它是直接与 LXC 通信的层。

**`overlay/`** 使用 AOSP 的标准叠加层机制（见 65.5 节）来替换框架或应用中的特定资源。典型目标包括设备的 `config.xml` 设置、区域设置默认值、品牌字符串以及任何预装应用的启动默认值。

**`overrides/`** 位于 `overlay/` 旁边，处理叠加系统无法表达的文件级覆盖。当叠加层修补 APK 内的资源值时，`overrides/` 则替换整个文件或脚本。

**`sepolicy/`** 是所需的 SELinux 策略增量，用于允许容器守护进程与 LXC 通信、挂载 rootfs、操作 cgroups、转发输入以及抓取帧缓冲——原生 AOSP 策略不允许其中任何一项，因为原生 AOSP 组件不做这些事情。

**`prebuilts/`** 包含 AOSP 构建自身不会生成的预编译工件——通常是 LXC 工具链二进制文件、并非每设备构建的辅助 shell 脚本，以及任何第三方 Debian 支持组件。

**`mlogwrapper/`** 是一个小工具，用于将 Maru 守护进程日志重定向到 Android 的日志基础设施（`logd`/`logcat`），以便调试 Maru 的开发者可以使用他们用于任何 Android 服务的相同工具。

**`scripts/`** 包含仓库级别的设置助手——在正常的 `m`/`make` 流程之外调用的东西，例如从 blueprints 构建输出中获取 Debian rootfs 并在系统镜像打包前将其放入每个产品的路径中。

### 65.14.6 blueprints 容器构建器

容器运行的 Debian rootfs 并非由 Soong 构建。它由另一个仓库 `maruos/blueprints` 构建，这是一个独立的 shell 管道：

- `build.sh` —— 主要构建入口点。读取蓝图，调用其每个蓝图的钩子，生成输出 tar 包。
- `build-with-docker.sh` —— 封装脚本，在 Docker 镜像内运行 `build.sh`，当构建主机缺少 `debootstrap` 或其他 Debian 工具时很有用。
- `plugin.sh` —— 任何蓝图源文件的样板。它强制每个蓝图提供两个 shell 函数：`blueprint_build` 和 `blueprint_cleanup`。
- `blueprint/debian/` —— 规范蓝图。README 确认：*"镜像构建逻辑被分离为称为蓝图的独立插件。规范实现是 `blueprint/debian`。"*

这种分离是有意为之的。AOSP 的构建系统在生成 Android 系统镜像和签名的引导镜像方面非常出色，但它完全不知道 Debian rootfs 是什么。Maru 没有教 Soong 认识 `debootstrap`，而是运行两个构建——一个 Soong/Make 用于 Android 端，另一个 Shell/`debootstrap` 用于 Debian 端——最后通过一个组装步骤将 rootfs 输出放入相应的产品目录。

这对自定义 ROM 作者意味着：当你的定制添加了一个完全陌生的环境（容器、VM、不同的 libc）时，正确的做法通常是一个 *兄弟* 构建系统，它导出一个 tar 包，而不是一个试图模拟那个陌生世界的 Soong 模块。

### 65.14.7 「Perspective」桥接层

`perspective/` 和 `include/perspective/` 目录承载了设计中最难归类部分：驱动整个聚合流程的 Android 驻留守护进程。从其结构位置（Android 用户空间，C++/Java 混合，`include/` 与源代码相邻）以及树中其余部分假设它所扮演的角色来看，它至少负责以下事项：

1. **显示接入检测。** 监听 `DisplayManager` 的 `onDisplayAdded` 回调（或更低级别的等效回调），并判断已接入的显示器是否为「桌面级」——足够大且是外部显示器——从而值得启动桌面视角。
2. **容器生命周期。** 在首次桌面接入时调用 `container/` 启动 LXC 容器，在最后一次桌面断开时停止它，如果 Maru 策略要求，也可能在屏幕关闭时使其休眠。
3. **输入路由。** 将键盘、鼠标以及可能的触摸事件从 Android 的输入系统转发到容器中，以便使用外部键盘的用户看到按键落在 Debian 中。
4. **音频路由。** 协调手机扬声器与桌面显示器通过 HDMI 提供的任何音频设备之间的音频输出。
5. **权限与认证。** 某种方式让用户确认已接入的显示器被允许托管桌面会话——Maru 不会向任何插入端口的人暴露 Debian 会话。

仓库组织表明，perspective 层是「导演」，而 `container/` 是「舞台监督」：一个决定应该发生什么，另一个实际移动 LXC 机械装置。这种分离对于任何编写长时间运行的 Android 服务（驱动非 Android 用户空间资源）的自定义 ROM 作者来说，是一个有用的模式。

### 65.14.8 mflinger 和 mclient：图形桥接

当 Debian 容器内的 X11 服务器绘制到其帧缓冲时，那些像素存在于容器的地址空间中——不同的挂载命名空间、不同的 `/dev`、不同的 GPU 内存视图。Android 的 `SurfaceFlinger` 负责在外部显示器上呈现，但它对此缓冲区一无所知。必须有某种软件来桥接两者，而 Maru 用于此桥接的设计异常优雅：它使 LXC 命名空间边界对 GPU 几乎不可见。

mflinger 位于自己的仓库 <https://github.com/maruos/mflinger>，独立于 `vendor_maruos`。README 只有一行：*"Maru OS 的图形缓冲区桥接器。"* 代码库以 C 为主（约 64% C，21% C++），包含 `src/`、`include/`、`lib/`、`tests/` 和 `scripts/` 目录——这是一个小型 Linux 系统服务的布局。

名称暗示了类比。Android 的 `SurfaceFlinger` 是消费者，它通过标准的 `ANativeWindow`/`BufferQueue` 生产者协议，从每个生产者（应用、相机 HAL、视频解码器等）获取图形缓冲区，并将其合成到显示器上。mflinger 则扮演容器帧的 *生产者* 角色：它向 SurfaceFlinger 请求一个由 `ANativeWindow` 支持的 Surface，将底层缓冲区交给 Linux 进行直接渲染，并在缓冲区准备好呈现时通知 SurfaceFlinger。

mflinger 架构分为两部分：

- **mflinger**（守护进程，Android 端）作为 Android 用户空间服务运行，由 `init.maru.rc` 启动。它创建一个附加到外部显示器的 Android `Surface`，并使用标准的 `ANativeWindow` C API 来出列 `GraphicBuffer` 槽。每个缓冲区由一个 gralloc 分配支持——在现代 AOSP 设备上通常是 **dma-buf**——其文件描述符 mflinger 可以传递给另一个命名空间中的进程。
- **mclient**（容器端客户端）随 Debian rootfs 一起提供。它通过 Unix 域套接字（使用 `SCM_RIGHTS` 辅助数据，这是 Linux 中用于在进程间传递内核管理 fd 的标准机制）从 mflinger 接收 dma-buf 文件描述符。这可以跨 LXC 命名空间边界工作，因为内核引用计数的是底层对象，而不是路径。然后 mclient `mmap` dma-buf（或通过 DRI3 将其作为 pixmap 导入），并将生成的内存区域作为根窗口的后备存储暴露给 X.org。

关键事实： **X.org 直接渲染到与 SurfaceFlinger 将要呈现的相同的物理 GPU 内存中。** 当 X 服务器提交一帧时，mclient 告诉 mflinger 缓冲区已准备好；mflinger 在 `ANativeWindow` 上调用 `queueBuffer`；SurfaceFlinger 拾取该缓冲区，将其包含在下一次外部显示器的合成通道中，用户就看到桌面了。没有中间的「容器帧缓冲」被复制跨边界——fd *就是* 边界，GPU 内存是共享的。

这与 Android 内部用于每个相机、编解码器和 OpenGL 表面的生产者/消费者模式相同；mflinger 通过将生产者端交给一个处于不同挂载命名空间中的进程，将其泛化了。

每帧的图形桥接。

```mermaid
sequenceDiagram
    participant SF as SurfaceFlinger
    participant MF as mflinger (Android)
    participant MC as mclient (container)
    participant X as X.org server
    participant XA as Xfce app

    Note over MF,SF: setup: mflinger creates a Surface for the external display
    Note over MF,MC: setup: mclient connects over UDS for fd transfer

    loop per frame
        MF->>SF: dequeueBuffer via ANativeWindow
        SF-->>MF: GraphicBuffer slot + dma-buf fd
        MF->>MC: send fd over UDS (SCM_RIGHTS)
        MC->>MC: mmap fd / import as DRI3 pixmap
        MC->>X: expose as root-window backing store
        XA->>X: draw request
        X->>MC: render directly into shared buffer
        MC-->>MF: frame complete
        MF->>SF: queueBuffer
        SF->>SF: composite onto external display
    end
```

这个设计的两个值得指出的后果：

- **跨 LXC 边界的零拷贝。** 没有任何像素在 Android 和容器的地址空间之间传输。只有文件描述符和小的协议消息跨越桥接。端到端开销受限于 GPU 渲染，而非 RAM 带宽或跨命名空间的开销。
- **每帧一次合成。** 因为 X.org 直接绘制到 SurfaceFlinger 将要呈现的缓冲区中，所以没有单独的「容器帧缓冲 → 宿主机帧缓冲」合成步骤。发生的合成次数与任何正常 Android 表面相同，这就是为什么该设计能够扩展到 1920×1080 外部显示器而不会在中端硬件上成为瓶颈。

`vendor_maruos/sepolicy/`（65.14.11）中的 Android 端 SELinux 策略允许 mflinger 获取 `ANativeWindow` 表面、通过 binder 与 SurfaceFlinger 通信，以及通过其 UDS 传出文件描述符；没有这些规则，守护进程在启动时就会被拒绝。暴露 mclient↔mflinger 套接字跨容器边界的绑定挂载，由 `vendor_maruos/container/`（65.14.5）中的容器模块在 LXC 启动时设置。

### 65.14.9 Linux 与 Android 之间的输入映射

图形桥接的补充是输入桥接——但它比图形桥接小得多，原因与图形桥接小的架构原因相同：Android 和 LXC 容器共享同一个内核。

键盘、鼠标和触摸硬件位于内核的输入子系统中，并通过 `/dev/input/event*` 节点暴露。因为只有一个内核，所以只有一组这些节点——每块硬件并非有独立的「Linux 输入设备」和「Android 输入设备」。Android 的 `InputReader`（位于 `system_server` 内，见第 22 章）通过 Android 的 `/dev/input/` 打开它们。容器通过其自身的 `/dev/input/` 命名空间看到相同的节点，Maru 在 LXC 启动时从宿主机绑定挂载这些节点。容器内的 X.org 通过 evdev 输入驱动读取它们——与 X.org 在标准 Debian 桌面上使用相同的 evdev 路径。没有像素拷贝，因为 GPU 内存是共享的；没有事件拷贝，因为内核设备节点是共享的。

因此，桥接实际做的是 *路由*——决定哪一方「拥有」每个设备。这些机制都是标准的 Linux 方式：

1. **设备枚举。** 当连接 USB 或蓝牙键盘、鼠标或触摸屏时，内核创建 `/dev/input/eventN`。类似 `udev` 的热插拔事件同时传播到 Android 的输入层和（通过绑定挂载）容器。
2. **每设备所有权。** Maru 的 perspective 守护进程（65.14.7）根据当前活跃的「视角」决定哪一方拥有每个设备：
   - 手机的内置触摸面板始终属于 Android——这些触摸需要驱动内部显示器上的 SystemUI 和应用，而非桌面。
   - 硬件按钮（电源、音量）始终属于 Android。
   - 外部 USB/BT 键盘和鼠标通常在桌面启动时属于桌面，否则属于 Android。
   - 外部触摸显示器的输入设备在桌面运行时属于桌面。
3. **通过 `EVIOCGRAB` 实现排他性。** 当拥有方需要成为设备的 *唯一* 读取者时，相关进程在事件节点上发起 `ioctl(fd, EVIOCGRAB, 1)`。否则，evdev 的读取路径是多播的——同一个 `/dev/input/eventN` 上的每个打开的文件描述符都会收到每个事件，这样 Android 和 X.org 都会分派同一个按键。使用 `EVIOCGRAB` 后，内核只向抓取该 fd 的进程传递事件，直到抓取被释放。
4. **跨显示触摸的坐标转换。** 触摸事件使用相对于原始面板分辨率的绝对坐标。在 Android 的 1080×1920 内部面板上的一次触摸，对于在一个 1920×1080 外部显示器上绘制的 X 服务器来说毫无意义。常见情况不涉及此问题——内部面板归 Android 所有，外部触摸显示器归桌面所有。不常见的情况是「将手机屏幕用作桌面的触摸板」，此时 perspective 守护进程读取内部面板事件，将坐标重新缩放到桌面空间，然后在虚拟设备上合成新事件。`CONFIG_INPUT_UINPUT`（65.14.3）启用了这种合成注入路径。常见路径不需要它。

整个管道对两端都是透明的。Android 的 `InputReader` 枚举其拥有的设备并正常分发；容器的 X 服务器枚举其拥有的设备并正常分发；只有中间的 perspective 守护进程知道哪一方当前拥有什么。

与图形桥接的对比正是这里的架构教训：当两个用户空间栈共享一个内核时，内核已抽象的任何内容（输入事件、网络套接字、fd、字符设备）都可以通过路由而非转发来共享。内核 *没有* 抽象的任何内容（支持 Surface 的 GPU 内存）必须像 65.14.8 那样通过显式的 fd 传递来桥接。Maru 的输入桥接之所以小，是因为内核完成了工作；图形桥接之所以小，是因为桥接借用了内核现有的 dma-buf fd 传递，而不是发明自己的像素传输。

### 65.14.10 Init 与启动集成

`init.maru.rc` 是声明启动集成的地方。Android 的 init 进程在启动时处理来自 `/system/etc/init/` 和 `/vendor/etc/init/` 的 `*.rc` 文件，定义服务和触发器。对于 MaruOS，该文件概念上包含：

- perspective 守护进程的 `service` 条目，带有正确的 `user`、`group` 和 `seclabel`，以便 SELinux 将其放入 Maru 域，并且 init 可以监督重启。
- 一个或多个 `on` 触发器——`on boot`、`on property:sys.boot_completed=1`，可能还有 `on property:maru.container.requested=1`——用于决定守护进程何时启动以及先运行哪些辅助设置。
- perspective 守护进程可能在其自身进程之外调用的任何辅助命令的 `socket` 或 `oneshot` 定义。

启动/启动流程如下所示：

MaruOS 从冷启动到第一个 X11 窗口的桌面启动过程。

```mermaid
sequenceDiagram
    participant Init as Android init (PID 1)
    participant Persp as Maru perspective daemon
    participant Disp as DisplayManagerService
    participant Cont as Maru container module
    participant LXC as lxc-start
    participant Deb as Debian systemd

    Init->>Persp: start service (on boot)
    Persp->>Disp: register DisplayListener
    Note over Persp,Disp: phone runs Android normally
    Disp->>Persp: onDisplayAdded (external)
    Persp->>Persp: classify as "desktop"
    Persp->>Cont: requestContainerStart
    Cont->>LXC: lxc-start -n maru
    LXC->>Deb: PID 1 inside container
    Deb->>Deb: bring up X.org + Xfce
    Persp->>Disp: route external display to container surface
    Persp->>Persp: route input events into container
    Note over Deb: user sees desktop on external display
```

该图明确说明的是，*用户可见的事件*——插入显示器——驱动了整个链条。没有调度好的容器；LXC 按需启动，并在 perspective 层认为应该关闭时关闭。这就是 README 中所说的 *"按需启动虚拟系统。"*

### 65.14.11 SELinux 影响

原生 AOSP SELinux 策略的设计假设没有 Android 进程需要启动 LXC 容器、挂载 rootfs 或操作 Android 的 lmkd/freezer 已拥有的 cgroups 之外的 cgroups。Maru 的 `sepolicy/` 目录提供了增量：

- 一个新的域——称之为 `maru_perspective` 和 `maru_container`——用于守护进程和任何辅助进程。
- 允许该域 `execute` LXC 工具链、`mount` 容器 rootfs 到 Maru 特定路径，以及写入容器使用的 cgroups 的规则。
- 允许守护进程绑定到外部显示器上的帧缓冲（或 surfaceflinger 等效物）的规则，因为容器内的 X11 需要在某个可见的地方绘制。
- 允许输入管道从 Android 的输入域进入 perspective 域，以便输入转发工作的规则。

有志于 ROM 开发的作者应该从中吸取的教训：任何添加具有高级能力的新系统服务的自定义 ROM 都必须编写新的 SELinux 策略，没有例外。成本不在于编写 `*.te` 文件本身（Maru 的 `sepolicy/` 很小），而在于开发过程中对 *拒绝的二分排查*。每次新的拒绝在首次命中时被记录一次，之后静默，这就是为什么在新设备上初次安装 Maru 构建通常需要通过审计过程。

### 65.14.12 Maru 系统应用的特权权限

`privapp-permissions-maru.xml` 位于 vendor 叠加层作用域，由 Android 的特权权限允许列表机制处理（见 65.4 节关于添加自定义应用的内容）。Maru 需要这个文件，因为它的 perspective 守护进程配套 APK——用户面向的 UI，用于确认桌面访问、管理容器设置以及显示「桌面活跃」通知——位于 `/system/priv-app/`，并声明了允许列表必须显式授予的权限。

对于 ROM 作者来说，这种形式很常见：

```xml
<permissions>
    <privapp-permissions package="com.maruos.perspective">
        <permission name="android.permission.SYSTEM_ALERT_WINDOW"/>
        <permission name="android.permission.MANAGE_DEVICE_ADMINS"/>
        <permission name="android.permission.WRITE_SECURE_SETTINGS"/>
        <!-- ...etc... -->
    </privapp-permissions>
</permissions>
```

具体条目由 Maru 自己决定；文件结构由 AOSP 规定。任何带有特权系统应用的自定义 ROM 都必须提供一个这样的文件，并且在启动时 `PackageManagerService` 的 `dexopt` 时间拒绝几乎总是可以追溯到此处缺少条目。

### 65.14.13 构建流程

将各部分组合起来，从源代码为支持的设备构建 MaruOS 的流程如下：

```bash
# 1. Set up the AOSP-style tree using Maru's manifest
mkdir maru && cd maru
repo init -u https://github.com/maruos/manifest.git -b maru-0.7
repo sync -j$(nproc)

# 2. Build the Debian rootfs separately (sibling build system)
cd vendor/maruos/blueprints   # (path depends on manifest layout)
./build.sh blueprint/debian
# Produces a rootfs tarball — Maru's scripts move it into the right
# product directory so it gets packaged into the system image.

# 3. Standard AOSP build flow for the chosen device
cd $TOP
source build/envsetup.sh
lunch maru_<device>-userdebug
m
```

与 65.8 节中的构建流程相比，有三点突出：

- **两个构建系统。** Soong/Make 管道不会运行 blueprints 管道。自定义 ROM 作者通过手动或包装脚本编排它们。
- **容器镜像是一个构建产物，而非源代码。** Debian rootfs 每个版本生产一次，签名后随 Maru 系统镜像一起提供。设备在安装时不会运行 `debootstrap`。
- **`lunch` 组合嵌入了 Maru。** `maru_<device>` 组合意味着产品 makefile 继承了 `device-maru.mk`（进而继承 `maru_build.mk`），这将引入 `vendor_maruos` 并开启 Maru 特有的构建标志。标准的 `lineage_<device>` lunch 会在没有 Maru 层的情况下构建同一个设备。

### 65.14.14 MaruOS 教给自定义 ROM 作者的

将 MaruOS 视为一个范例而非特例，有三点教训可以推广到该特定项目之外：

1. **叠加层模型非常灵活。** 65.3–65.5 节将叠加层描述为一种改变资源值和提供少量 APK 的方式。MaruOS 展示了 *上限*：你可以通过 vendor 叠加层 + sepolicy + init.rc + 一个兄弟构建系统来添加整整第二个操作系统，而无需复刻 AOSP 源代码树本身。如果你的定制可以表示为放入 `/system/`、`/vendor/`、`/product/` 或 `/system_ext/` 的文件加上 init 规则和 SELinux 策略，那么你不需要修补 AOSP。
2. **委托硬件支持。** Maru 复刻 LineageOS 的设备树，而不是维护自己的每设备 HAL 复刻。结果是 Maru 维护者可以专注于聚合层，并从 LineageOS 的季度设备节奏中受益。任何与硬件支持对抗的自定义 ROM 都将签署一份永无止境的工作量；让上游去做吧。
3. **将陌生世界与 Soong 分离。** Debian 容器的构建管道基于 shell，位于一个单独的仓库中。Soong 永远不需要知道 `debootstrap` 是什么。两个系统在一个单一的 tar 包产物处相遇。每当你的自定义 ROM 需要提供一些 *不是* Android 系统镜像的东西时——容器 rootfs、单独许可的固件 blob、配套微控制器的 Buildroot 镜像——将该产物建模为一个传递文件的兄弟构建。

### 65.14.15 局限性与权衡

MaruOS 也是一个有用的案例研究，展示了这种方法的 *代价*。诚实地审视这些权衡：

- **设备支持狭窄。** 在多个设备上维护聚合层意味着追踪每个 LineageOS 设备分支，验证每个设备上的 LXC 内核特性集，并重新测试显示路由。真正的 Maru 版本一次只为少数设备提供，这对于一个小团队来说是合适的，但远不及「适用于每台 Android 手机」的承诺。
- **共享内核，共享暴露面。** LXC 比 VM 便宜得多，但共享内核。可从 Debian 容器内部访问的内核漏洞也会触及 Android 用户空间和引导加载程序。Maru 很难在隔离性上与虚拟化桌面产品竞争。
- **与 Android 文件系统没有隔离。** 默认情况下，LXC 容器可以配置为暴露大量宿主机文件系统。Maru 的容器/perspective 桥接必须仔细决定它绑定挂载哪些宿主机路径，不挂载哪些；搞错了会向 Debian 应用暴露 Android 用户数据。
- **维护债务。** 两个构建系统、两个用户空间栈和一个自定义桥接层，要在 AOSP 版本升级中持续运行，工作量巨大。每年 Android 字母版本都会在 `DisplayManager`、输入分发和 SELinux 方面带来行为变化，perspective 守护进程必须适应这些变化。
- **上游不确定性。** Maru 的设计早于 Android Computer Control 框架（51.3 节）以及原生 Android 中桌面模式的形式化。聚合型 UI 现在更接近一等上游关注点，这可能会使 Maru 的方法过时，也可能为其提供更好的基础。上面的案例研究最好看作是 *快照*，展示了一个生产级自定义 ROM 在 Android 12 时代可用的 AOSP 原语下所达到的状态。

这里的教训与 65.14.14 中的教训是对称的：正是同样的叠加层机制灵活性，让一个小团队能够交付一款手机到桌面的聚合 ROM，同时也分摊了成本。每增加一层雄心，就增加一层维护。考虑将模型推到多远时，自定义 ROM 作者应首先规划一个现实的设备列表和一个现实的发布节奏。
## 65.15 动手尝试

在 Android 17（`android17-release`）检出上完成以下练习。这些练习贯穿本章的完整流程，从注册产品到签名、页大小正确的镜像，因此前面的练习是后续练习的前提条件。

1. **注册并 lunch 你自己的产品。** 创建 `device/AospBook/bookphone/`，包含第 65.3 节中的四个文件（`AndroidProducts.mk`、`bookphone.mk`、`device.mk`、`BoardConfig.mk`），执行 `source build/envsetup.sh`，然后运行 `list_products | grep bookphone` 和 `lunch bookphone-trunk_staging-userdebug`。确认 `printconfig` 报告 `TARGET_PRODUCT=bookphone`。

2. **确认构建执行器。** 运行 `m nothing` 并观察输出：Android 17 中默认执行器为 Siso。重新使用 `SOONG_NINJA=ninja m nothing` 运行，注意构建仍能通过经典 Ninja 成功完成。在 `build/soong/ui/build/config.go`（`NINJA_DEFAULT = NINJA_SISO`）中交叉检查默认值。

3. **验证平台版本三元组。** lunch 之后，在已启动的镜像上运行 `adb shell getprop ro.build.version.sdk` 并确认值为 `37`，运行 `getprop ro.build.version.release` 确认值为 `17`。追溯这些值到 `build/release/flag_values/trunk_staging/RELEASE_PLATFORM_SDK_VERSION.textproto` 和 `RELEASE_PLATFORM_VERSION_LAST_STABLE.textproto`。

4. **构建 16 KB 页大小的镜像。** 构建 `sdk_phone16k_x86_64-trunk_staging-userdebug`，启动模拟器，运行 `adb shell getconf PAGE_SIZE`（预期 `16384`）和 `getprop ro.product.build.16k_page.enabled`。然后添加一个 4 KB 对齐的预编译 `.so`，观察其在 16 KB 目标上加载失败；从源代码重新编译该 `.so`，观察其加载成功。

5. **签名并打包发布构建。** 使用 `development/tools/make_key` 生成密钥，设置 `PRODUCT_DEFAULT_DEV_CERTIFICATE` / `PRODUCT_CERTIFICATE_OVERRIDES`，运行 `m dist`，然后用 `build/make/tools/releasetools/sign_target_files_apks.py -o -d <keys>` 重新签名，并通过 `ota_from_target_files.py` 生成完整 OTA。使用 `build/make/tools/releasetools/check_ota_package_signature.py` 验证 OTA 包的签名。

6. **使用 Kleaf 构建自定义内核。** 同步 `common-android-mainline`，运行 `tools/bazel run //common:kernel_x86_64_dist -- --dist_dir=out/x86_64/dist`，将生成的 `bzImage` 放入 `prebuilts/qemu-kernel/x86_64/6.12/`，然后使用你的内核启动模拟器。确认你的 `printk` 行出现在 `adb logcat -b kernel` 中。

7. **添加并发现自定义 AIDL HAL。** 实现第 65.12 节中的 `IBookLight` HAL，包含其 VINTF 片段和 SELinux 策略，然后使用 `adb shell lshal | grep booklight` 验证框架能够看到它，并确认 logcat 中没有关于它的 `avc: denied` 行。

如果想深入探索，下面的源映射指向每个步骤所依赖的子系统。

| 主题 | 源代码位置 | 描述 |
|-------|----------------|-------------|
| 构建系统 | `build/make/core/` | GNU Make 构建规则 |
| Soong 构建 | `build/soong/` | Blueprint/Soong 构建系统 |
| 构建执行器 | `build/soong/ui/build/config.go` | Siso/Ninja 选择（`NINJA_DEFAULT`） |
| 发布配置 | `build/release/` | 版本/SDK 标志（`RELEASE_PLATFORM_*`） |
| 产品配置 | `build/make/target/product/` | 基础产品 makefile |
| Goldfish 设备 | `device/generic/goldfish/` | 模拟器设备树 |
| 框架配置 | `frameworks/base/core/res/res/values/config.xml` | 可覆盖的框架值 |
| SystemUI | `frameworks/base/packages/SystemUI/` | 系统 UI 源代码 |
| 启动动画 | `frameworks/base/cmds/bootanimation/` | 启动动画播放器 |
| HAL 接口 | `hardware/interfaces/` | AIDL HAL 定义 |
| 发布工具 | `build/make/tools/releasetools/` | 签名和 OTA 工具 |
| 安全密钥 | `build/make/target/product/security/` | 默认签名密钥 |
| SELinux 策略 | `system/sepolicy/` | 基础 SELinux 策略 |
| Init 系统 | `system/core/init/` | Init 进程源代码 |
| SystemServer | `frameworks/base/services/java/com/android/server/SystemServer.java` | 服务启动 |
## 65.16 总结

本章完整讲述了从零构建自定义 Android ROM 的整个过程：

| 节 | 主题 | 关键成果 |
|---------|-------|-------------|
| 65.1 | 规划 | 定义了 AospBook ROM 的范围与架构 |
| 65.2 | 环境搭建 | 完整的构建主机配置；树内 JDK；默认使用 Siso |
| 65.3 | 设备配置 | `AndroidProducts.mk`、`device.mk`、`BoardConfig.mk` |
| 65.4 | 自定义应用 | 镜像中的预构建 APK 和源码构建应用 |
| 65.5 | 框架行为 | 运行时资源覆盖（RRO）、源码修改、自定义系统服务 |
| 65.6 | 开机动画 | `bootanimation.zip` 的创建与安装 |
| 65.7 | 系统用户界面（SystemUI） | 状态栏、快捷设置、主题叠加层 |
| 65.8 | 构建与刷机 | `m` 命令、模拟器启动、`fastboot flash`、16 KB 页面大小 |
| 65.9 | 调试 | logcat、dumpsys、Perfetto、Winscope、SELinux |
| 65.10 | 分发 | 密钥生成、签名、OTA 包 |
| 65.11 | 内核 | 自定义内核构建（Kleaf）、内核模块 |
| 65.12 | 硬件抽象层（HAL） | 自定义 AIDL HAL 定义与实现 |
| 65.13 | 整合应用 | 端到端的构建、测试与发布流水线 |
| 65.14 | 案例分析 | MaruOS 作为融合型自定义 ROM |

**核心要点：**

1. **在修改源码之前，先从覆盖层入手。** 运行时资源覆盖（RRO）和产品配置能赋予你极大的自定义能力，而无需触及框架代码，这让你的 ROM 在 AOSP 更新时更易于维护。

2. **设备树是你的领域。** `device/AospBook/bookphone/` 下的所有内容都与 AOSP 隔离，并且能干净地通过 `repo sync` 保持同步。

3. **SELinux 不是可选项。** 每个自定义服务、硬件抽象层（HAL）和守护进程都需要 SELinux 策略。先使用 `audit2allow` 从拒绝事件生成初始策略，再将这些策略精炼到尽可能严格。

4. **绝不要使用测试密钥发布。** 在向任何人分发你的 ROM 之前，务必生成唯一的签名密钥。

5. **模拟器是你最好的朋友。** 在实际硬件上操作之前，你可以在模拟器上开发和测试 95% 的 ROM 自定义内容。

本章所讲述的技术构成了每一个主要自定义 ROM 项目的基础。无论你是在构建一个注重隐私的 ROM、一个企业级管理方案，还是仅仅希望从内到外理解 Android 的工作原理，能够构建、自定义、签名并分发完整的 Android 系统镜像，正是掌握 AOSP 的最高体现。