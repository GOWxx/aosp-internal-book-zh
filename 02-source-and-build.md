# 第 2 章：源代码与构建系统

Android 开源项目（Android Open Source Project）跨越数千个 Git 仓库（Git repositories），交付数亿行代码。构建它需要一个高度定制化的工具链（bespoke toolchain），该工具链历经十余年演进，从递归式 GNU Make，到 Soong/Blueprint 元构建系统（meta-build system），直至近期向 Bazel 迁移。本章将遍历整个流水线：获取源代码，理解构建系统的三个层次，配置产品（product），定义模块（modules），生成镜像（images），并在模拟器（emulator）上运行最终产物。

本章中的每个路径和代码片段均基于 AOSP 的 `android17-release` 分支进行了验证。在引用源文件时，我们会给出其相对于树根（tree root）的位置，以便您在自己的检出（checkout）中对照阅读。

---
## 2.1 获取源代码

### 2.1.1 前提条件与硬件要求

在您拉取 AOSP 之前，工作站需要满足一些基本要求：

| 资源 | 最低要求 | 推荐配置 |
|----------|---------|-------------|
| 磁盘空间（仅源码） | 250 GB | 400 GB（包含一次构建输出） |
| 磁盘空间（含构建） | 400 GB | 600 GB+（强烈建议 SSD） |
| 内存 | 32 GB | 64 GB+ |
| CPU | 4 核 | 16+ 核（构建高度并行） |
| 操作系统 | Ubuntu 22.04+ / macOS（Intel 或 Apple Silicon） | Ubuntu 24.04 LTS |
| 文件系统 | 区分大小写（Linux 上为 ext4） | ext4 或 APFS（macOS） |

构建系统要求文件系统区分大小写。在 macOS 上，APFS 在单独的宗卷上默认区分大小写；在 Linux 上 ext4 原生区分大小写。使用 NTFS 或 HFS+（不区分大小写）会导致难以察觉的构建失败。

在 Debian/Ubuntu 主机上还需要安装以下软件包：

```bash
sudo apt-get install git-core gnupg flex bison build-essential \
  zip curl zlib1g-dev libc6-dev-i386 x11proto-core-dev \
  libx11-dev lib32z1-dev libgl1-mesa-dev libxml2-utils \
  xsltproc unzip fontconfig python3
```

### 2.1.2 `repo` 工具

AOSP 并不是一个单一的 Git 仓库。它是由 **`repo`** 工具将 *数百* 个 Git 仓库拼接而成的集合。`repo` 是一个 Python 封装的 Git 辅助工具，管理以下内容：

- 一次性拉取和同步大量 Git 仓库
- 维护描述仓库所在位置及其跟踪分支/标签的 *清单（manifest）* 文件
- 为主题分支、将代码审查提交到 Gerrit 等跨仓库工作流提供便捷命令

按以下方式安装 `repo`：

```bash
# Create a directory for the repo tool
mkdir -p ~/bin
export PATH=~/bin:$PATH

# Download the latest repo launcher
curl https://storage.googleapis.com/git-repo-downloads/repo > ~/bin/repo
chmod a+x ~/bin/repo
```

`repo` 启动器是一个小型引导脚本。首次使用时，它会从 `https://gerrit.googlesource.com/git-repo` 下载完整的 `repo` 实现。

**为什么不使用单一的 Git 仓库？** Git 在包含数百万个文件的仓库中扩展性不佳。即使使用 Git 的高效对象存储，对 AOSP 体量的单体仓库进行克隆、分支创建和状态检查也会变得非常缓慢。多仓库方案还支持：

- **独立的项目历史：** 每个子系统（框架、内核、外部库）都有自己的提交历史，可以独立分支。
- **选择性检出：** 您可以仅同步所需的代码树部分。
- **访问控制：** 不同仓库可以有不同的所有者和审查要求。
- **fork 与变基：** 当 AOSP 导入上游项目（例如 BoringSSL、ICU、LLVM）时，将它们保留为独立仓库会更简洁。

应熟悉的关键 `repo` 子命令：

| 命令 | 用途 |
|---------|---------|
| `repo init` | 初始化新的工作空间 |
| `repo sync` | 拉取并更新所有仓库 |
| `repo start` | 在一个或多个仓库中启动新的主题分支 |
| `repo upload` | 上传更改以进行代码审查（Gerrit） |
| `repo status` | 显示所有仓库的工作树状态 |
| `repo diff` | 显示所有仓库的统一差异 |
| `repo forall` | 在每个仓库中运行命令 |
| `repo info` | 显示清单相关信息 |
| `repo manifest` | 输出解析后的清单 |
| `repo branches` | 显示已有的主题分支 |
| `repo prune` | 删除已合并的主题分支 |

一些 `repo forall` 示例：

```bash
# Find all repositories that have uncommitted changes
repo forall -c 'git status --short' | grep -v "^$"

# Count total lines of code across all C/C++ files
repo forall -c 'find . -name "*.cpp" -o -name "*.c" -o -name "*.h" \
  | xargs wc -l 2>/dev/null' | tail -1

# Run git gc in every repository (compact storage)
repo forall -c 'git gc --auto'
```

### 2.1.3 初始化工作空间：`repo init`

获取源代码的第一步是初始化工作空间目录：

```bash
mkdir aosp && cd aosp

# Initialize with a specific branch
repo init -u https://android.googlesource.com/platform/manifest \
  -b android17-release
```

`repo init` 的关键标志：

| 标志 | 用途 |
|------|---------|
| `-u URL` | 清单仓库的 URL |
| `-b BRANCH` | 要检出的分支或标签 |
| `-m MANIFEST` | 仓库内的清单文件（默认：`default.xml`） |
| `--depth=N` | 浅克隆深度（节省磁盘空间和时间） |
| `--partial-clone` | 使用 Git 部分克隆（按需下载 blob） |
| `--clone-filter=blob:limit=10M` | 仅提早获取 10 MB 以下的 blob |
| `-g GROUP` | 仅同步特定组中的项目 |
| `--repo-rev=REV` | 将 repo 工具自身固定到特定版本 |

执行 `repo init` 后，工作空间内会创建一个 `.repo/` 目录：

```
aosp/
  .repo/
    manifests/          <-- The manifest Git repository
      default.xml       <-- The primary manifest file
      GLOBAL-PREUPLOAD.cfg
    manifests.git/      <-- Bare clone of the manifest repo
    manifest.xml        <-- Symlink to the active manifest
    repo/               <-- The repo tool's own source code
    project.list        <-- Cached list of project paths
    project-objects/    <-- Shared bare Git repos (if using --reference)
    projects/           <-- Bare Git repos for each project
```

### 2.1.4 清单文件

清单（manifest）文件是描述代码树由哪些仓库组成及其位置的唯一真实来源。理解清单至关重要，因为它定义了整个源代码树的 *形态*——哪些项目存在、它们跟踪哪些分支以及它们如何组织到目录中。

AOSP 当前位于 `.repo/manifests/default.xml`（1122 行）的默认清单开头如下：

```xml
<?xml version="1.0" encoding="UTF-8"?>
<manifest>

  <remote  name="aosp"
           fetch=".."
           review="https://android-review.googlesource.com/" />
  <default revision="android17-release"
           remote="aosp"
           sync-j="4" />

  <superproject name="platform/superproject" remote="aosp" revision="android-latest-release"/>
  <contactinfo bugurl="go/repo-bug" />

  <!-- BEGIN open-source projects -->
  <project path="build/make" name="platform/build" groups="pdk,sysui-studio" >
    <linkfile src="CleanSpec.mk" dest="build/CleanSpec.mk" />
    <linkfile src="buildspec.mk.default" dest="build/buildspec.mk.default" />
    <linkfile src="core" dest="build/core" />
    <linkfile src="envsetup.sh" dest="build/envsetup.sh" />
    <linkfile src="target" dest="build/target" />
    <linkfile src="tools" dest="build/tools" />
  </project>
  <project path="build/blueprint" name="platform/build/blueprint"
           groups="pdk,tradefed" />
  <project path="build/soong" name="platform/build/soong"
           groups="pdk,tradefed,sysui-studio" >
    <linkfile src="root.bp" dest="Android.bp" />
    <linkfile src="bootstrap.bash" dest="bootstrap.bash" />
  </project>
  ...
</manifest>
```

**来源：** `.repo/manifests/default.xml`

清单的关键元素：

| 元素 | 用途 |
|---------|---------|
| `<remote>` | 定义一个 Git 服务器（名称、拉取 URL、Gerrit 审查 URL） |
| `<default>` | 设置默认的修订版本、远程服务器和同步并行度 |
| `<project>` | 一个 Git 仓库：将 `name`（服务器端）映射到 `path`（本地路径） |
| `<linkfile>` | 检出后创建符号链接（`build/make` 大量使用） |
| `<copyfile>` | 检出后复制文件 |
| `<superproject>` | 指向用于原子快照的 Git 超级项目 |
| `<include>` | 包含另一个清单片段 |
| `groups` | 将项目分配到组以便选择性同步 |

注意 `build/make` 的 `<linkfile>` 条目：它们在顶层路径（如 `build/envsetup.sh`、`build/core/` 和 `build/target/`）创建符号链接，以便旧版脚本能在它们的历史位置上找到这些文件。

同样值得注意：`build/soong` 项目创建了两个关键的符号链接：

- `root.bp` 成为代码树根目录下的 `Android.bp`（Soong 的入口点）
- `bootstrap.bash` 成为代码树根目录下的 `bootstrap.bash`

清单还在 `<default>` 元素中定义了 `sync-j="4"`，这意味着 `repo sync` 默认会使用 4 个并行拉取线程。您可以在命令行中使用 `-j16` 或更高的值进行覆盖，以便在良好的网络连接下更快地同步。

#### 清单结构深入解析

清单文件是分层的。详细了解每个元素：

**`<remote>` 元素：**
```xml
<remote name="aosp"
        fetch=".."
        review="https://android-review.googlesource.com/" />
```

- `name`：由 `<project>` 元素使用的标签，指示仓库托管在哪个服务器上。
- `fetch`：拉取的基础 URL。`".."` 表示“相对于清单 URL”，因此如果清单位于 `https://android.googlesource.com/platform/manifest`，则 `".."` 解析为 `https://android.googlesource.com/`。
- `review`：Gerrit 代码审查服务器 URL。`repo upload` 使用此 URL 提交更改以供审查。

**`<default>` 元素：**
```xml
<default revision="android17-release"
         remote="aosp"
         sync-j="4" />
```

- `revision`：所有未指定自身修订版本的项目所使用的默认分支/标签。
- `remote`：所有项目的默认远程服务器。
- `sync-j`：同步操作的默认并行度。

**`<project>` 元素：**
```xml
<project path="build/make" name="platform/build" groups="pdk,sysui-studio" >
    <linkfile src="envsetup.sh" dest="build/envsetup.sh" />
</project>
```

- `path`：此仓库在本地代码树中检出的位置。
- `name`：服务器上的仓库名称（附加到远程服务器的拉取 URL 之后）。
- `groups`：此项目所属的逗号分隔的组列表。
- `revision`：（可选）覆盖此项目的默认修订版本。
- `clone-depth`：（可选）浅克隆深度。
- 子元素：`<linkfile>`、`<copyfile>`、`<annotation>`。

**`<superproject>` 元素：**
```xml
<superproject name="platform/superproject" remote="aosp"
              revision="android-latest-release"/>
```

这指向一个 Git 超级项目，它跟踪特定时间点上每个组成仓库的 SHA-1 值。它可以实现整个代码树的原子快照，这对于可复现构建和二分调试非常有用。

#### 本地清单

您可以通过在 `.repo/local_manifests/` 中创建 **本地清单** 文件来定制清单，而无需修改原始清单。例如，添加一个自定义项目：

```xml
<!-- .repo/local_manifests/my_projects.xml -->
<?xml version="1.0" encoding="UTF-8"?>
<manifest>
  <project path="vendor/mycompany"
           name="mycompany/vendor"
           remote="myremote"
           revision="main" />
  <remote name="myremote"
          fetch="https://github.com/mycompany/" />
</manifest>
```

要移除上游清单中定义的项目：

```xml
<manifest>
  <remove-project name="platform/external/some-project" />
</manifest>
```

当 OEM 或 SoC 供应商需要将其专有组件添加到代码树中而不 fork 上游清单时，这特别有用。

### 2.1.5 同步源代码：`repo sync`

初始化完成后，拉取所有源代码：

```bash
# Full sync with 16 parallel threads
repo sync -j16
```

对于完整的 AOSP 检出，这会下载大约 100 GB 的 Git 数据（已压缩）。首次同步需要 1 到 3 小时，具体取决于网络速度。您可以使用部分克隆来大幅缩短时间：

```bash
# Partial clone: blobs are fetched on demand
repo init -u https://android.googlesource.com/platform/manifest \
  -b android17-release \
  --partial-clone \
  --clone-filter=blob:limit=10M

repo sync -c -j16 --no-tags
```

`repo sync` 的关键标志：

| 标志 | 用途 |
|---------|---------|
| `-j N` | 并行拉取任务数 |
| `-c` | 仅拉取当前分支（更快） |
| `--no-tags` | 跳过拉取标签（节省时间和空间） |
| `--optimized-fetch` | 仅拉取发生变化的项目 |
| `--prune` | 删除过时的分支 |
| `-f` | 即使某个项目失败也继续执行 |

### 2.1.6 部分同步与组

您并不总是需要完整的代码树。清单将项目分配到 **组**，您可以仅同步特定的组：

```bash
# Sync only PDK (Platform Development Kit) projects
repo init -u https://android.googlesource.com/platform/manifest \
  -b android17-release \
  -g pdk

repo sync -j16
```

清单中可见的组包括 `pdk`、`tradefed`、`cts`、`device`、`vendor` 以及像 `yukawa` 和 `hikey` 这样针对特定设备的组。

您也可以同步个别项目：

```bash
# Sync only the frameworks/base repository
repo sync frameworks/base

# Sync multiple specific projects
repo sync frameworks/base packages/apps/Settings system/core
```

**组操作：**

```bash
# Sync everything EXCEPT device-specific projects
repo init ... -g default,-device

# Sync only PDK and tradefed groups
repo init ... -g pdk,tradefed

# List all projects and their groups
repo list -g
```

组系统支持包含和排除。特殊组 `default` 包含没有显式分配组的项目。在组名前加上 `-` 前缀表示将其排除。

**使用组节省磁盘空间：**

| 同步配置 | 大致大小 |
|-------------------|-----------------|
| 完全同步（所有组） | ~100 GB（Git 数据） |
| 仅 PDK（`-g pdk`） | ~60 GB |
| 仅最小构建系统 | ~20 GB |
| 部分克隆 + 仅当前分支 | ~30 GB |

### 2.1.7 使用主题分支

在多个仓库上进行开发时，`repo` 提供主题分支管理：

```bash
# Start a topic branch in specific projects
repo start my-feature frameworks/base packages/apps/Settings

# Start a topic branch in all projects
repo start my-feature --all

# Check the status of all topic branches
repo branches

# Upload changes for code review
repo upload

# Delete merged topic branches
repo prune
```

`repo upload` 命令会打包您的本地提交并将其推送到 Gerrit 进行代码审查。Gerrit 是 Google 基于网页的代码审查工具，所有 AOSP 贡献都通过 `https://android-review.googlesource.com/` 上的 Gerrit 进行。

### 2.1.8 仓库布局

完全同步后，顶层目录结构类似如下：

```
aosp/
  Android.bp           <-- Symlink to build/soong/root.bp
  art/                 <-- Android Runtime (ART)
  bionic/              <-- C library, dynamic linker, libm
  bootable/            <-- Recovery, bootloader libraries
  build/               <-- Build system
    blueprint/         <-- Blueprint parser and framework
    make/              <-- Make-based build system (legacy + glue)
    soong/             <-- Soong build system (Go)
    pesto/             <-- Bazel experiments
    release/           <-- Release configuration
  cts/                 <-- Compatibility Test Suite
  dalvik/              <-- Dalvik (historical, mostly superseded by ART)
  development/         <-- Developer tools and samples
  device/              <-- Device-specific configuration
    generic/           <-- Emulator targets (goldfish, cuttlefish)
    google/            <-- Pixel and Google devices
  external/            <-- Third-party open-source projects
  frameworks/          <-- Android framework
    base/              <-- Core framework (Java + native)
    native/            <-- SurfaceFlinger, Binder, etc.
  hardware/            <-- HAL definitions and implementations
  kernel/              <-- Kernel build configuration and prebuilts
  libcore/             <-- Core Java libraries (OpenJDK)
  libnativehelper/     <-- JNI helper library
  packages/            <-- System apps and services
    apps/              <-- Settings, Launcher, Camera, etc.
    modules/           <-- Mainline modules (APEX packages)
  prebuilts/           <-- Prebuilt compilers, SDKs, tools
  system/              <-- Low-level system components (init, adb, etc.)
  tools/               <-- Various development tools
  vendor/              <-- Vendor-specific code
```

根目录下的 `Android.bp` 文件实际上是指向 `build/soong/` 的符号链接：

```
// build/soong/root.bp
// Soong finds all Android.bp and Blueprints files in the source tree,
// subdirs= and optional_subdirs= are obsolete and this file no longer
// needs a list of the top level directories that may contain Android.bp
// files.
```

**来源：** `build/soong/root.bp`

这个看似空白的文件很重要：它向 Soong 发出信号，表明这是源代码树的根目录，Soong 应递归发现其下的所有 `Android.bp` 文件。

---
## 2.2 构建系统（Build System）架构

### 2.2.1 历史演进

AOSP 构建系统已经历了三个主要代际：

```mermaid
timeline
    title AOSP Build System Evolution
    2008-2015 : GNU Make
             : Android.mk files
             : Recursive make
             : Slow, hard to maintain
    2015-2020 : Soong (Make + Blueprint)
             : Android.bp files
             : Declarative modules
             : Go-based build logic
    2020-present : Soong + Bazel (experimental)
                 : Kleaf kernel builds
                 : Remote Build Execution (RBE)
```

**第一代：GNU Make（2008–2015）。**
最初的 Android 构建系统是纯粹的 GNU Make。每个模块都在 `Android.mk` 文件中通过 Make 变量和 include 指令来描述。典型的 Android.mk 文件如下所示：

```makefile
# Legacy Android.mk format (still supported but deprecated)
LOCAL_PATH := $(call my-dir)

include $(CLEAR_VARS)
LOCAL_MODULE := libexample
LOCAL_SRC_FILES := example.cpp
LOCAL_SHARED_LIBRARIES := liblog libutils
LOCAL_C_INCLUDES := $(LOCAL_PATH)/include
LOCAL_CFLAGS := -Wall -Werror
include $(BUILD_SHARED_LIBRARY)
```

这套系统虽然能用，但饱受 Make 的常见问题困扰：

- **增量构建缓慢：** 每次调用时，Make 都需要重新评估整个依赖图，解析成千上万个 Makefile 的 include。
- **变量作用域脆弱：** Make 变量默认是全局的，当两个模块意外共享同一个变量名时，容易引发难以察觉的错误。
- **并行处理困难：** 递归 Make 在跨目录边界时本质上是顺序执行的。
- **缺乏依赖约束：** 任何 Makefile 都可以引用其他任何 Makefile 中的任何变量，导致无法推理模块边界。
- **错误信息糟糕：** 在层层嵌套的 include 链中，一旦出错，所产生的错误信息几乎无法解读。

在其鼎盛时期，基于 Make 的构建系统拥有超过 10,000 个 `Android.mk` 文件，甚至还没开始编译，解析就要花上数小时。

**第二代：Soong/Blueprint（2015 年至今）。**
Google 引入了 Soong 作为替代方案，采用三层架构（下文将详述）。如今模块在 `Android.bp` 文件中声明，使用一种简单的、声明式的、类 JSON 的语法。构建逻辑本身用 Go 语言编写。Make 仍然作为一层薄薄的胶合层存在，用于产品配置和镜像组装，但新模块必须总是定义在 `Android.bp` 中。

从 Make 到 Soong 的迁移是渐进式的：`androidmk` 工具可执行自动转换，两个系统共存。经过多个 Android 版本，越来越多的模块已完成转换。在当前的版本中，绝大部分平台模块都使用 `Android.bp`。

Soong 背后的核心洞察是 **声明（declaration）与逻辑（logic）的分离**。在 Make 中，构建文件的格式 *本身* 就是编程语言——你在同一个文件中声明模块并编写构建逻辑。而在 Soong 中，`Android.bp` 文件是纯粹声明式的（没有条件语句、没有循环），所有构建逻辑都在 Soong 二进制文件内的 Go 代码中。这使得 `Android.bp` 文件更简单，也更不容易出错。

**第三代：Bazel（2020 年至今，实验性）。**
Google 一直在致力于将构建系统迁移到 Bazel，即其内部 Blaze 构建系统的开源版本。剩余工作通过 `build/pesto/` 目录进行跟踪。在当前版本中，Bazel 用于内核构建（Kleaf）和一些选定实验，但平台构建仍由 Soong 驱动。（更早的 `bp2build` 工具曾将 `Android.bp` 文件转换为 Bazel `BUILD` 文件，该工具已从代码树中移除。）

迁移到 Bazel 的动力在于：

- **构建密封性（Build hermeticity）：** Bazel 会为每个构建动作（build action）创建沙箱，确保可复现性。
- **远程执行（Remote execution）：** 构建动作可以分布到机器集群上执行。
- **内容寻址缓存（Content-addressable caching）：** 构建结果可以在开发者、CI 系统甚至不同分支之间共享。
- **可扩展性（Scalability）：** Bazel 为超大型代码库设计（Google 的内部单一代码仓包含数十亿行代码）。

然而，迁移像 AOSP 这样复杂的构建系统是一项多年的工作，在可预见的未来，Soong 仍将是主要的构建系统。

### 2.2.2 三层架构

现代 AOSP 构建系统由三层组成，每一层都使用不同的技术实现：

```mermaid
graph TB
    subgraph "Layer 1: Blueprint"
        BP[build/blueprint/]
        BPC["context.go"]
        BPP[parser/]
        BPG[proptools/]
        BP --> BPC
        BP --> BPP
        BP --> BPG
    end

    subgraph "Layer 2: Soong"
        SG[build/soong/]
        SGC[cc/ - C/C++ modules]
        SGJ[java/ - Java modules]
        SGA[apex/ - APEX modules]
        SGR[rust/ - Rust modules]
        SGP[python/ - Python modules]
        SGF[filesystem/ - Image building]
        SG --> SGC
        SG --> SGJ
        SG --> SGA
        SG --> SGR
        SG --> SGP
        SG --> SGF
    end

    subgraph "Layer 3: Make Glue"
        MK[build/make/]
        MKC[core/ - Build logic]
        MKT[target/ - Product configs]
        MKL[tools/ - Utilities]
        MK --> MKC
        MK --> MKT
        MK --> MKL
    end

    subgraph "Output"
        NJ[Ninja Manifest]
        IMG[system.img, vendor.img, ...]
    end

    BPP -->|parses| ABPF[Android.bp files]
    BPC -->|drives| SG
    SG -->|generates| NJ
    MK -->|product config| SG
    NJ -->|executes| IMG

    style BP fill:#4a90d9,color:#fff
    style SG fill:#50b848,color:#fff
    style MK fill:#e8a838,color:#fff
    style NJ fill:#888,color:#fff
```

让我们详细看看每一层。

### 2.2.3 第一层：Blueprint（`build/blueprint/`）

Blueprint 是元构建框架（meta-build framework）——一个 Go 库，提供解析模块定义文件、解析依赖关系、运行变更器（mutator）以及生成 Ninja 构建规则的基础设施。Blueprint 并**不特定于 Android**；它是一个通用工具。

`build/blueprint/` 中的 `doc.go` 文件对该框架进行了描述：

```go
// Blueprint is a meta-build system that reads in Blueprints files that
// describe modules that need to be built, and produces a Ninja
// (https://ninja-build.org/) manifest describing the commands that need
// to be run and their dependencies.  Where most build systems use built-in
// rules or a domain-specific language to describe the logic how modules are
// converted to build rules, Blueprint delegates this to per-project build
// logic written in Go.
```

**来源：** `build/blueprint/doc.go`

Blueprint 的核心是 `context.go`（6,486 行，约 195 KB），其中定义了 `Context` 结构体——协调整个构建过程并经历四个阶段的中心状态对象：

```go
// A Context contains all the state needed to parse a set of Blueprints files
// and generate a Ninja file.  The process of generating a Ninja file proceeds
// through a series of four phases.  Each phase corresponds with a some methods
// on the Context object
//
//          Phase                            Methods
//       ------------      -------------------------------------------
//    1. Registration         RegisterModuleType, RegisterSingletonType
//
//    2. Parse                    ParseBlueprintsFiles, Parse
//
//    3. Generate            ResolveDependencies, PrepareBuildActions
//
//    4. Write                           WriteBuildFile
```

**来源：** `build/blueprint/context.go`，第 117–131 行

四个阶段的详细信息：

```mermaid
graph LR
    A[1. Registration] --> B[2. Parse]
    B --> C[3. Generate]
    C --> D[4. Write]

    A -->|"RegisterModuleType<br/>RegisterSingletonType"| A
    B -->|"Parse Android.bp<br/>files recursively"| B
    C -->|"ResolveDependencies<br/>Run Mutators<br/>PrepareBuildActions"| C
    D -->|"WriteBuildFile<br/>output: build.ninja"| D

    style A fill:#4a90d9,color:#fff
    style B fill:#50b848,color:#fff
    style C fill:#e8a838,color:#fff
    style D fill:#d94a4a,color:#fff
```

1. **注册（Registration）：** 模块类型（例如 `cc_binary`、`java_library`）和单例（singleton）在 Context 中注册。每个模块类型对应一个 Go 工厂函数。

2. **解析（Parse）：** 发现并解析代码树中所有的 `Android.bp` 文件。Blueprint 解析器读取类 JSON 语法，并利用反射填充 Go 结构体。

3. **生成（Generate）：** 解析模块之间的依赖关系。*变更器* 按注册顺序运行——它们可以自上而下或自下而上地访问模块，以传播信息或将模块拆分为多个变体（variant，例如每个目标架构一个变体）。然后每个模块生成其构建动作。

4. **写入（Write）：** 累积的构建动作被序列化到一个 Ninja manifest 文件中。

`build/blueprint/` 下的关键目录：

| 目录/文件 | 用途 |
|-----------|------|
| `context.go` | 核心协调（6,486 行） |
| `parser/` | Blueprint 文件解析器 |
| `proptools/` | 属性反射和操作工具 |
| `pathtools/` | 文件路径工具和 glob 匹配 |
| `depset/` | 依赖集合实现（类似 Bazel depset） |
| `bpfmt/` | Blueprint 文件格式化器 |
| `bpmodify/` | 编程式 Blueprint 文件修改工具 |
| `bootstrap/` | 自举启动逻辑 |
| `gobtools/` | 用于序列化的 Go 二进制工具 |
| `gotestmain/` | 测试主程序生成器 |
| `gotestrunner/` | 测试运行器工具 |
| `metrics/` | 构建指标和事件处理 |
| `incremental.go` | 增量构建支持 |
| `live_tracker.go` | 对依赖项的实时文件跟踪 |

#### Blueprint 变更器（Mutator）

变更器是 Blueprint 中最重要的概念之一。变更器是一个能够访问并可能修改模块的函数。变更器用于：

- **变体创建（Variant creation）：** 单个模块声明可以被拆分为多个*变体*。例如，一个 `cc_library` 会被拆分为设备变体和主机变体，并进一步拆分为架构变体（arm64、x86_64 等）。
- **依赖传播（Dependency propagation）：** 一个模块的信息可以被推送到其依赖项中（反之亦然）。
- **属性默认值设置：** 可以基于全局构建配置计算默认值。

变更器按照特定顺序运行：

```mermaid
graph LR
    A["Pre-deps<br/>Mutators"] --> B["Dependency<br/>Resolution"]
    B --> C["Post-deps<br/>Mutators"]
    C --> D["Final-deps<br/>Mutators"]
    D --> E["Generate<br/>Build Actions"]

    style A fill:#4a90d9,color:#fff
    style B fill:#50b848,color:#fff
    style C fill:#e8a838,color:#fff
    style D fill:#d94a4a,color:#fff
    style E fill:#9b59b6,color:#fff
```

1. **依赖前变更器（Pre-deps mutators）** 在依赖解析之前运行。它们可以添加依赖或创建变体。
2. **依赖解析（Dependency resolution）** 将依赖名称与实际模块匹配。
3. **依赖后变更器（Post-deps mutators）** 在依赖解析之后运行。它们可以访问依赖信息。
4. **最终依赖变更器（Final-deps mutators）** 最后运行，用于后期阶段的修改。

例如，APEX 系统使用依赖后变更器为出现在每个 APEX 中的库创建独立的变体：

```go
// From build/soong/apex/apex.go
func RegisterPostDepsMutators(ctx android.RegisterMutatorsContext) {
    ctx.BottomUp("apex_unique", apexUniqueVariationsMutator)
    ctx.BottomUp("mark_platform_availability", markPlatformAvailability)
    ctx.InfoBasedTransition("apex",
        android.NewGenericTransitionMutatorAdapter(&apexTransitionMutator{}))
}
```

**来源：** `build/soong/apex/apex.go`，第 66–71 行

#### Blueprint 提供者（Provider）

提供者是 Blueprint 在模块之间传递信息的机制。当模块生成构建动作时，它可以设置*提供者*数据，其依赖项随后可以读取这些数据。这比 Make 的全局变量更有结构性：

```go
// Provider declaration (from build/soong/cc/cc.go)
var CcObjectInfoProvider = blueprint.NewProvider[CcObjectInfo]()

// Setting a provider (in the generating module)
ctx.SetProvider(CcObjectInfoProvider, CcObjectInfo{
    ObjFiles:   objFiles,
    TidyFiles:  tidyFiles,
    KytheFiles: kytheFiles,
})

// Reading a provider (in a dependent module)
if info, ok := ctx.OtherModuleProvider(dep, CcObjectInfoProvider); ok {
    // Use info.ObjFiles, etc.
}
```

### 2.2.4 第二层：Soong（`build/soong/`）

Soong 是 Android 真正的构建系统。它构建在 Blueprint *之上*，注册了 Android 特定的模块类型、变更器和单例。`build/soong/` 目录包含 59 个子目录，按其处理的模块类型或构建功能进行组织。

摘自 `build/soong/README.md`：

```
Soong is one of the build systems used in Android, which is controlled
by files called Android.bp. There is also the legacy Make-based build
system that is controlled by files called Android.mk.

Android.bp file are JSON-like declarative descriptions of "modules" to
build; a "module" is the basic unit of building that Soong understands,
similarly to how "target" is the basic unit of building for Make.
```

**来源：** `build/soong/README.md`，第 1–8 行

对构建逻辑的进一步描述：

```
The build logic is written in Go using the blueprint framework.
Build logic receives module definitions parsed into Go structures
using reflection and produces build rules. The build rules are
collected by blueprint and written to a ninja build file.
```

**来源：** `build/soong/README.md`，第 610–614 行

`build/soong/` 的关键子目录：

| 目录 | 用途 | 关键文件 |
|-----------|------|-----------|
| `cc/` | C/C++ 模块类型（`cc_binary`、`cc_library` 等） | `cc.go`、`library.go`、`binary.go` |
| `java/` | Java/Kotlin 模块类型（`java_library`、`android_app` 等） | `java.go`、`app.go`、`sdk_library.go` |
| `apex/` | APEX 模块类型（`apex.go` 含 3,096 行） | `apex.go`、`builder.go`、`key.go` |
| `rust/` | Rust 模块类型 | `rust.go`、`library.go` |
| `python/` | Python 模块类型 | `python.go` |
| `sh/` | Shell 脚本模块类型 | `sh_binary.go` |
| `genrule/` | 通用构建规则模块 | `genrule.go` |
| `android/` | Soong 核心框架（模块基类、架构处理） | `module.go`、`arch.go`、`paths.go` |
| `filesystem/` | 镜像文件构建 | `filesystem.go` |
| `ui/` | 构建界面和进度报告 | `build.go` |
| `cmd/` | 命令行入口点 | `soong_build/`、`soong_ui/` |
| `bpf/` | BPF 程序编译 | `bpf.go` |
| `sdk/` | SDK 快照生成 | `sdk.go` |
| `snapshot/` | 供应商快照管理 | `snapshot.go` |
| `linkerconfig/` | 链接器命名空间配置 | `linkerconfig.go` |
| `aconfig/` | 构建标志（aconfig）集成 | `aconfig.go` |
| `bin/` | 用于 `m`、`mm`、`mmm` 等的 Shell 脚本 | `m`、`mm`、`mmm` |
| `kernel/` | 内核相关的构建逻辑 | `kernel.go` |

#### Go 代码内部：模块注册

每个模块类型都通过 Go 的 `init()` 函数向 Soong 注册。让我们看看三大类模块家族是如何注册自身的。

**C/C++ 模块**（`build/soong/cc/cc.go`，4,885 行）：

```go
// This file contains the module types for compiling C/C++ for Android,
// and converts the properties into the flags and filenames necessary to
// pass to the compiler.  The final creation of the rules is handled in
// builder.go
package cc
```

**来源：** `build/soong/cc/cc.go`，第 15–19 行

C/C++ 模块系统定义了大量的数据结构来跟踪编译状态。例如，`LinkerInfo` 结构体捕获了所有链接依赖关系：

```go
type LinkerInfo struct {
    WholeStaticLibs []string
    StaticLibs      []string  // modules to statically link
    SharedLibs      []string  // modules to dynamically link
    HeaderLibs      []string  // header-only dependencies
    SystemSharedLibs []string
    ...
}
```

**来源：** `build/soong/cc/cc.go`，第 81–99 行

`cc/` 目录包含超过 30 个 Go 文件，每个文件处理 C/C++ 编译的一个不同方面：

| 文件 | 用途 | 行数 |
|------|------|------|
| `cc.go` | 核心模块类型和属性 | 4,885 |
| `builder.go` | Ninja 规则生成 | ~2,000 |
| `binary.go` | `cc_binary` 实现 | ~500 |
| `library.go` | `cc_library` 实现 | ~2,000 |
| `sanitize.go` | ASan/TSan/UBSan 集成 | ~1,500 |
| `ndk_sysroot.go` | NDK sysroot 管理 | ~400 |
| `stl.go` | C++ STL 选择 | ~300 |
| `cmake_snapshot.go` | CMake 项目生成 | ~400 |
| `check.go` | 构建一致性检查 | ~200 |

**Java 模块**（`build/soong/java/java.go`，4,176 行）：

```go
// This file contains the module types for compiling Java for Android,
// and converts the properties into the flags and filenames necessary
// to pass to the Module.  The final creation of the rules is handled
// in builder.go
package java

func registerJavaBuildComponents(ctx android.RegistrationContext) {
    ctx.RegisterModuleType("java_defaults", DefaultsFactory)
    ctx.RegisterModuleType("java_library", LibraryFactory)
    ctx.RegisterModuleType("java_library_static", LibraryStaticFactory)
    ctx.RegisterModuleType("java_library_host", LibraryHostFactory)
    ctx.RegisterModuleType("java_binary", BinaryFactory)
    ctx.RegisterModuleType("java_binary_host", BinaryHostFactory)
    ctx.RegisterModuleType("java_test", TestFactory)
    ctx.RegisterModuleType("java_test_helper_library", TestHelperLibraryFactory)
    ctx.RegisterModuleType("java_test_host", TestHostFactory)
    ctx.RegisterModuleType("java_test_import", JavaTestImportFactory)
    ctx.RegisterModuleType("java_import", ImportFactory)
    ctx.RegisterModuleType("java_import_host", ImportFactoryHost)
    ctx.RegisterModuleType("java_device_for_host", DeviceForHostFactory)
    ctx.RegisterModuleType("java_host_for_device", HostForDeviceFactory)
    ctx.RegisterModuleType("dex_import", DexImportFactory)
    ctx.RegisterModuleType("java_api_library", ApiLibraryFactory)
    ctx.RegisterModuleType("java_api_contribution", ApiContributionFactory)
    ...
}
```

**来源：** `build/soong/java/java.go`，第 50–70 行

**Genrule 模块**（`build/soong/genrule/genrule.go`，1,103 行）：

```go
// A genrule module takes a list of source files ("srcs" property), an
// optional list of tools ("tools" property), and a command line ("cmd"
// property), to generate output files ("out" property).
package genrule

func RegisterGenruleBuildComponents(ctx android.RegistrationContext) {
    ctx.RegisterModuleType("genrule_defaults", defaultsFactory)
    ctx.RegisterModuleType("gensrcs", GenSrcsFactory)
    ctx.RegisterModuleType("genrule", GenRuleFactory)
    ...
}
```

**来源：** `build/soong/genrule/genrule.go`，第 15–68 行

`genrule` 模块类型在代码生成、协议缓冲区编译、AIDL 接口生成以及任何需要运行任意命令来生成源文件的情况下特别有用。

#### Soong 构建流程内部原理

当 `soong_ui` 启动构建时，它会按照以下内部步骤进行：

```mermaid
graph TB
    subgraph "soong_ui (build driver)"
        UI1[Parse command-line flags]
        UI2[Set up logging & metrics]
        UI3[Check environment]
        UI4[Run Soong phase]
        UI5[Run Kati phase]
        UI6[Combine ninja files]
        UI7[Run Ninja]
        UI8[Report results]

        UI1 --> UI2 --> UI3 --> UI4 --> UI5 --> UI6 --> UI7 --> UI8
    end

    subgraph "soong_build (Soong proper)"
        SB1[Bootstrap: compile soong_build itself]
        SB2[Discover all Android.bp files]
        SB3[Parse Android.bp files into AST]
        SB4[Instantiate Go module objects]
        SB5[Run pre-deps mutators]
        SB6[Resolve all dependencies]
        SB7[Run post-deps mutators]
        SB8[Run final-deps mutators]
        SB9["Call GenerateAndroidBuildActions<br/>on every module"]
        SB10[Write out/soong/build.ninja]

        SB1 --> SB2 --> SB3 --> SB4 --> SB5 --> SB6 --> SB7 --> SB8 --> SB9 --> SB10
    end

    UI4 --> SB1

    style UI4 fill:#4a90d9,color:#fff
    style SB1 fill:#50b848,color:#fff
    style SB9 fill:#e8a838,color:#fff
```

关键步骤是 **GenerateAndroidBuildActions**。这是每个模块类型都必须实现的方法。它会检查模块的属性，解析其依赖关系，并生成 Ninja 构建规则（编译命令、链接命令、文件复制等）。

构建的入口点是 `build/soong/soong_ui.bash`：

```bash
#!/bin/bash -eu
source $(cd $(dirname $BASH_SOURCE) &> /dev/null && pwd)/../make/shell_utils.sh
require_top

# To track how long we took to startup.
case $(uname -s) in
  Darwin)
    export TRACE_BEGIN_SOONG=`$TOP/prebuilts/build-tools/path/darwin-x86/date +%s%3N`
    ;;
  *)
    export TRACE_BEGIN_SOONG=$(date +%s%N)
    ;;
esac

setup_cog_env_if_needed
set_network_file_system_type_env_var

# Save the current PWD for use in soong_ui
export ORIGINAL_PWD=${PWD}
export TOP=$(gettop)
source ${TOP}/build/soong/scripts/microfactory.bash

soong_build_go soong_ui android/soong/cmd/soong_ui
soong_build_go mk2rbc android/soong/mk2rbc/mk2rbc
soong_build_go rbcrun rbcrun/rbcrun
soong_build_go release-config android/soong/cmd/release_config/release_config

cd ${TOP}
exec "$(getoutdir)/soong_ui" "$@"
```

**来源：** `build/soong/soong_ui.bash`

这个脚本引导启动基于 Go 的构建系统：它首先编译 `soong_ui`（构建驱动程序）和几个辅助工具，然后执行 `soong_ui`，由它来编排整个构建过程。

### 2.2.5 第三层：Make 胶合层（`build/make/`）

虽然 Soong 负责模块编译，GNU Make（通过 Kati，一个为 Android 优化的 Make 克隆版）仍然扮演着重要角色：

- **产品配置（Product configuration）：** `PRODUCT_*` 变量、`BoardConfig.mk` 和设备 makefile 仍然是用 Make 编写的。
- **镜像组装（Image assembly）：** 将已编译的工件组合成分区镜像（`system.img`、`vendor.img` 等）的规则位于 Make 中。
- **旧式模块：** 部分模块仍然使用 `Android.mk`（不过每个版本都在减少）。

`build/make/` 目录包含 26 个顶级条目：

| 目录/文件 | 用途 |
|-----------|------|
| `core/` | 核心构建逻辑（include、规则、模块定义） |
| `target/` | 产品与板级配置文件 |
| `tools/` | 构建工具（releasetools、signapk 等） |
| `envsetup.sh` | Shell 环境设置脚本（1,210 行） |
| `common/` | 共享构建逻辑 |
| `packaging/` | 包组装规则 |
| `Changes.md` | 构建系统变更日志 |
| `shell_utils.sh` | Shell 工具函数 |

在构建过程中各层之间的关系如下：

```mermaid
sequenceDiagram
    participant Dev as Developer
    participant UI as soong_ui
    participant SB as soong_build
    participant BP as Blueprint
    participant Kati as Kati (Make)
    participant Ninja as Ninja

    Dev->>UI: m droid (or just m)
    UI->>SB: Run Soong build phase
    SB->>BP: Parse all Android.bp files
    BP-->>SB: Module definitions
    SB->>SB: Run mutators
    SB->>SB: Generate build rules
    SB-->>UI: out/soong/build.ninja

    UI->>Kati: Run Make phase
    Kati->>Kati: Parse Android.mk files
    Kati->>Kati: Process product config
    Kati-->>UI: out/build-<product>.ninja

    UI->>UI: Combine ninja files
    UI->>Ninja: Execute combined ninja
    Ninja->>Ninja: Build all targets
    Ninja-->>Dev: out/target/product/<device>/
```

### 2.2.6 Soong README：模块定义

Soong 的 README（`build/soong/README.md`）提供了 `Android.bp` 语法的权威参考。以下是它所记录的的关键元素。

**模块结构：**

```
cc_binary {
    name: "gzip",
    srcs: ["src/test/minigzip.c"],
    shared_libs: ["libz"],
    stl: "none",
}
```

README 中指出：“每个模块都必须有一个 `name` 属性，并且该值必须在所有 Android.bp 文件中唯一。”

**来源：** `build/soong/README.md`，第 43–48 行

**变量：**

```
gzip_srcs = ["src/test/minigzip.c"],

cc_binary {
    name: "gzip",
    srcs: gzip_srcs,
    shared_libs: ["libz"],
    stl: "none",
}
```

“变量的作用域仅限于其声明所在的文件后续部分以及所有子 Android.bp 文件。变量不可变（immutable），但有一个例外——可以使用 `+=` 赋值对其追加，但仅限在它被引用之前。”

**来源：** `build/soong/README.md`，第 76–91 行

**支持的类型：**

| 类型 | 语法 |
|------|--------|
| 布尔值 | `true` 或 `false` |
| 整数 | `42` |
| 字串串 | `"hello"` |
| 字串串列表 | `["a", "b", "c"]` |
| 映射 | `{key1: "val", key2: ["val2"]}` |

**注释：** 支持 `/* */` 和 `//` 两种风格。

**默认模块（Defaults modules）：**

```
cc_defaults {
    name: "gzip_defaults",
    shared_libs: ["libz"],
    stl: "none",
}

cc_binary {
    name: "gzip",
    defaults: ["gzip_defaults"],
    srcs: ["src/test/minigzip.c"],
}
```

**来源：** `build/soong/README.md`，第 126–142 行

默认模块允许在多个模块定义之间共享属性，减少重复。

---
## 2.3 `envsetup.sh` 与 `lunch`

### 2.3.1 引入 `envsetup.sh`

每个 AOSP 构建会话都从引入环境设置脚本开始：

```bash
source build/envsetup.sh
```

此脚本位于 `build/make/envsetup.sh`（共1210行），并通过清单的 `<linkfile>` 指令以符号链接形式链接到顶层 `build/envsetup.sh`。

脚本在加载时执行以下操作：

1. **确定源码树根目录**，使用 `_gettop_once` 函数：

```bash
function _gettop_once
{
    local TOPFILE=build/make/core/envsetup.mk
    if [ -n "$TOP" -a -f "$TOP/$TOPFILE" ] ; then
        # The following circumlocution ensures we remove symlinks from TOP.
        (cd "$TOP"; PWD= /bin/pwd)
    else
        if [ -f $TOPFILE ] ; then
            PWD= /bin/pwd
        else
            local HERE=$PWD
            local T=
            while [ \( ! \( -f $TOPFILE \) \) -a \( "$PWD" != "/" \) ]; do
                \cd ..
                T=`PWD= /bin/pwd -P`
            done
            \cd "$HERE"
            if [ -f "$T/$TOPFILE" ]; then
                echo "$T"
            fi
        fi
    fi
}
```

**源文件：** `build/make/envsetup.sh`，第 22-47 行

该函数沿目录树向上查找 `build/make/core/envsetup.mk` 作为标记文件。这是构建系统识别 AOSP 检出根目录的规范方式。

2. **引入 `shell_utils.sh`：** 导入常用 shell 工具函数。

3. **通过 `set_global_paths()` 设置全局路径**：

```bash
function set_global_paths()
{
    ...
    ANDROID_GLOBAL_BUILD_PATHS=$T/build/soong/bin
    ANDROID_GLOBAL_BUILD_PATHS+=:$T/build/bazel/bin
    ANDROID_GLOBAL_BUILD_PATHS+=:$T/development/scripts
    ANDROID_GLOBAL_BUILD_PATHS+=:$T/prebuilts/devtools/tools

    # add kernel specific binaries
    if [ $(uname -s) = Linux ] ; then
        ANDROID_GLOBAL_BUILD_PATHS+=:$T/prebuilts/misc/linux-x86/dtc
        ANDROID_GLOBAL_BUILD_PATHS+=:$T/prebuilts/misc/linux-x86/libufdt
    fi
    ...
    export PATH=$ANDROID_GLOBAL_BUILD_PATHS:$PATH
}
```

**源文件：** `build/make/envsetup.sh`，第 265-321 行

此函数将构建工具、Bazel 二进制文件、模拟器预构建项和设备树编译器（dtc）添加到 `PATH` 中。

4. **通过 `source_vendorsetup()` 引入供应商设置脚本**：

```bash
function source_vendorsetup() {
    unset VENDOR_PYTHONPATH
    local T="$(gettop)"
    local allowed=
    local vendorsetups=()

    # Find all relevant files in a single traversal to improve performance.
    while IFS= read -r f; do
        if [[ -z "$f" ]]; then continue; fi
        if [[ "$f" == *allowed-vendorsetup_sh-files ]]; then
            ...
            allowed="$T/$f"
        elif [[ "$f" == *vendorsetup.sh ]]; then
            vendorsetups+=("$f")
        fi
    done < <(cd "$T" && find -L device vendor product -maxdepth 4 \
        \( -name 'allowed-vendorsetup_sh-files' -o -name 'vendorsetup.sh' \) \
        2>/dev/null | sort)
    ...
    for f in "${vendorsetups[@]}"; do
        if [ -z "$allowed" ]; then
            echo "including $f"; . "$T/$f"
        ...
        fi
    done

    setup_cog_env_if_needed
}
```

**源文件：** `build/make/envsetup.sh`，第 1067-1113 行

此函数发现并执行 `device/`、`vendor/` 和 `product/` 目录下的 `vendorsetup.sh` 文件。当前实现为了性能只做单次 `find` 遍历，并遵守一个可选的 `allowed-vendorsetup_sh-files` 允许列表；当该列表存在时，会限制哪些 `vendorsetup.sh` 文件被引入。这些脚本通常用于添加特定设备的 lunch 组合或设置供应商特定的环境变量。

5. **通过 `addcompletions()` 为命令添加 Shell 补全**，如 `lunch`、`m`、`adb` 和 `fastboot`。

6. **可选地恢复上一次的 lunch 选择**，当设置了 `USE_LEFTOVERS=1` 时。

### 2.3.2 `envsetup.sh` 定义的关键函数

该脚本定义了许多 shell 函数，它们在引入脚本后便可使用。以下是最重要的几个：

| 函数 | 用途 |
|----------|---------|
| `lunch` | 选择构建目标（产品、发布版本、变体） |
| `tapas` | 配置非捆绑应用构建 |
| `banchan` | 配置非捆绑 APEX 构建 |
| `m` | 从源码树根目录构建（委托给 `soong_ui.bash`） |
| `mm` | 构建当前目录下的模块 |
| `mmm` | 构建指定目录下的模块 |
| `croot` | `cd` 到源码树根目录 |
| `gomod` | `cd` 到特定模块的目录 |
| `godir` | `cd` 到匹配模式的目录 |
| `adb` | 封装器，确保使用源码树中的 adb |
| `fastboot` | 封装器，确保使用源码树中的 fastboot |
| `make` | 重定向到 `soong_ui.bash --make-mode` |
| `printconfig` | 显示当前构建配置 |
| `leftovers` | 恢复上一次 lunch 选择 |

`make` 函数值得注意——它拦截了系统的 `make` 命令：

```bash
function get_make_command()
{
    # If we're in the top of an Android tree, use soong_ui.bash instead of make
    if [ -f build/soong/soong_ui.bash ]; then
        # Always use the real make if -C is passed in
        for arg in "$@"; do
            if [[ $arg == -C* ]]; then
                echo command make
                return
            fi
        done
        echo build/soong/soong_ui.bash --make-mode
    else
        echo command make
    fi
}

function make()
{
    _wrap_build $(get_make_command "$@") "$@"
}
```

**源文件：** `build/make/envsetup.sh`，第 1016-1036 行

这意味着在 AOSP 源码树中输入 `make`，实际上调用的是 `soong_ui.bash --make-mode`，而不是直接调用 GNU Make。

### 2.3.3 `lunch` 命令

`lunch` 是选择构建目标的枢纽命令。它设置三个基本变量：

| 变量 | 用途 | 示例 |
|----------|---------|---------|
| `TARGET_PRODUCT` | 为哪个设备/产品构建 | `aosp_arm64` |
| `TARGET_RELEASE` | 发布版本配置 | `trunk_staging` |
| `TARGET_BUILD_VARIANT` | 构建变体（eng/userdebug/user） | `eng` |

`lunch` 函数支持两种格式：

```bash
# New format (recommended): positional arguments
lunch aosp_arm64 trunk_staging eng

# Legacy format: dash-separated
lunch aosp_arm64-trunk_staging-eng
```

如果省略发布版本和变体，它们分别默认为 `trunk_staging` 和 `eng`：

```bash
function lunch()
{
    ...
    # Handle the new format.
    if [[ -z $legacy ]]; then
        product=$1
        release=$2
        if [[ -z $release ]]; then
            release=trunk_staging
        fi
        variant=$3
        if [[ -z $variant ]]; then
            variant=eng
        fi
    fi

    # Validate the selection and set all the environment stuff
    _lunch_meat $product $release $variant
    ...
}
```

**源文件：** `build/make/envsetup.sh`，第 535-581 行

`_lunch_meat` 函数承担了主要工作：

```bash
function _lunch_meat()
{
    local product=$1
    local release=$2
    local variant=$3

    TARGET_PRODUCT=$product \
    TARGET_RELEASE=$release \
    TARGET_BUILD_VARIANT=$variant \
    TARGET_BUILD_APPS= \
    build_build_var_cache
    if [ $? -ne 0 ]
    then
        if [[ "$product" =~ .*_(eng|user|userdebug) ]]
        then
            echo "Did you mean -${product/*_/}? (dash instead of underscore)"
        fi
        return 1
    fi
    export TARGET_PRODUCT=$(_get_build_var_cached TARGET_PRODUCT)
    export TARGET_BUILD_VARIANT=$(_get_build_var_cached TARGET_BUILD_VARIANT)
    export TARGET_RELEASE=$release
    export TARGET_BUILD_TYPE=release
    export TARGET_BUILD_APPS=

    set_stuff_for_environment
    ...
}
```

**源文件：** `build/make/envsetup.sh`，第 449-493 行

该函数：

1. 调用 `soong_ui.bash --dumpvars-mode` 来解析并缓存构建变量
2. 导出 `TARGET_PRODUCT`、`TARGET_BUILD_VARIANT`、`TARGET_RELEASE` 和 `TARGET_BUILD_TYPE`
3. 调用 `set_stuff_for_environment()`，该函数会设置 `PATH`、`JAVA_HOME`、`ANDROID_PRODUCT_OUT` 等环境变量
4. 打印当前配置

### 2.3.4 构建变体

三种构建变体控制了包含哪些内容以及如何构建：

| 变体 | 描述 | `ro.debuggable` | `adb` | 优化 |
|---------|-------------|-----------------|-------|---------------|
| `user` | 生产构建。访问受限。 | `0` | 默认关闭 | 完全优化 |
| `userdebug` | 类似 user，但具有 root 访问权限和调试工具。 | `1` | 开启 | 完全优化 |
| `eng` | 开发构建。额外工具，不进行优化。 | `1` | 开启 | 降低优化 |

变体用于选择安装哪些软件包。例如，仅 `eng` 的软件包包括如 `strace` 这样的开发工具，而 `user` 构建则排除它们。

### 2.3.5 `envsetup.mk` 与 `config.mk`

在 `lunch` 设置环境变量之后，构建系统的 Make 层通过 `build/make/core/envsetup.mk` 和 `build/make/core/config.mk` 读取它们。

`envsetup.mk` 建立基础构建变量：

```makefile
# Variables we check:
#     HOST_BUILD_TYPE = { release debug }
#     TARGET_BUILD_TYPE = { release debug }
# and we output a bunch of variables, see the case statement at
# the bottom for the full list
#     OUT_DIR is also set to "out" if it's not already set.

# ...

# The product defaults to generic on hardware
ifeq ($(TARGET_PRODUCT),)
TARGET_PRODUCT := aosp_arm64
endif

# the variant -- the set of files that are included for a build
ifeq ($(strip $(TARGET_BUILD_VARIANT)),)
TARGET_BUILD_VARIANT := eng
endif
```

**源文件：** `build/make/core/envsetup.mk`，第 1-85 行

它还会检测主机配置：

```makefile
# HOST_OS
ifneq (,$(findstring Linux,$(UNAME)))
  HOST_OS := linux
endif
ifneq (,$(findstring Darwin,$(UNAME)))
  HOST_OS := darwin
endif

# HOST_ARCH
ifneq (,$(findstring x86_64,$(UNAME)))
  HOST_ARCH := x86_64
  HOST_2ND_ARCH := x86
  HOST_IS_64_BIT := true
endif
```

**源文件：** `build/make/core/envsetup.mk`，第 122-183 行

并定义分区输出目录：

```makefile
TARGET_COPY_OUT_SYSTEM := system
TARGET_COPY_OUT_SYSTEM_DLKM := system_dlkm
TARGET_COPY_OUT_DATA := data
TARGET_COPY_OUT_VENDOR := $(_vendor_path_placeholder)
TARGET_COPY_OUT_PRODUCT := $(_product_path_placeholder)
TARGET_COPY_OUT_SYSTEM_EXT := $(_system_ext_path_placeholder)
TARGET_COPY_OUT_ODM := $(_odm_path_placeholder)
```

**源文件：** `build/make/core/envsetup.mk`，第 254-289 行

`config.mk` 是顶级配置包含文件。它以阻止直接调用的守卫语句开始：

```makefile
ifndef KATI
$(warning Directly using config.mk from make is no longer supported.)
$(warning )
$(warning If you are just attempting to build, you probably need to re-source envsetup.sh:)
$(warning )
$(warning $$ source build/envsetup.sh)
$(error done)
endif

BUILD_SYSTEM :=$= build/make/core
BUILD_SYSTEM_COMMON :=$= build/make/common
```

**源文件：** `build/make/core/config.mk`，第 1-22 行

`ifndef KATI` 守卫告诉我们一个重要细节：基于 Make 的构建并没有使用标准的 GNU Make。它使用的是 **Kati**，一个用 Go 语言编写的 Make 实现，它更快，并且更兼容 Android 的构建模式。

### 2.3.6 Kati：Make 的替代品

Kati（在较旧的源码树中位于 `build/kati/`，现在是预构建工具的一部分）是 Google 的 Make 兼容构建工具。它旨在解决 GNU Make 在 Android 构建上的性能问题：

- **更快的解析：** Kati 解析 Makefile 的速度比 GNU Make 快得多。
- **更好的缓存：** Kati 在两次调用之间缓存解析后的 Makefile 结果。
- **生成 Ninja 文件：** Kati 不是直接执行构建命令，而是生成 Ninja 清单文件，然后由 Ninja 执行。
- **兼容性：** Kati 力求成为 GNU Make 的直接替代品，尽管它有意不支持某些极少使用的 Make 特性。

在 AOSP 构建中，Kati 处理：

- 产品配置（`PRODUCT_*` 变量）
- 板级配置（`BOARD_*` 变量）
- 镜像组装规则
- 剩余的 `Android.mk` 模块

Kati 的输出是 `out/build-<TARGET_PRODUCT>.ninja`，它随后与 Soong 的 `out/soong/build.ninja` 合并为单个 `out/combined-<TARGET_PRODUCT>.ninja`，由 Ninja 执行。

### 2.3.7 构建变量的流动

理解构建变量的流动对于调试构建配置问题至关重要：

```mermaid
graph TB
    subgraph "Shell Environment"
        ENV["TARGET_PRODUCT<br/>TARGET_BUILD_VARIANT<br/>TARGET_RELEASE"]
    end

    subgraph "soong_ui"
        SUI["Reads environment<br/>variables"]
    end

    subgraph "Soong (Go)"
        SGO["Reads config via<br/>soong.&lt;TARGET_PRODUCT&gt;.variables"]
    end

    subgraph "Kati (Make)"
        KAT["envsetup.mk reads<br/>TARGET_PRODUCT etc."]
        PC["product_config.mk<br/>resolves product MK files"]
        BC["board_config.mk<br/>loads BoardConfig.mk"]

        KAT --> PC --> BC
    end

    subgraph "Ninja"
        NIN["Receives resolved<br/>variables as build<br/>rule parameters"]
    end

    ENV -->|lunch exports| SUI
    SUI -->|passes to| SGO
    SUI -->|passes to| KAT
    SGO -->|soong/build.ninja| NIN
    BC -->|build-product.ninja| NIN

    style ENV fill:#4a90d9,color:#fff
    style SGO fill:#50b848,color:#fff
    style KAT fill:#e8a838,color:#fff
    style NIN fill:#d94a4a,color:#fff
```

Make 层中的变量解析链如下：

1. `build/make/core/config.mk` 是顶级入口点
2. 它包含 `build/make/core/envsetup.mk`，后者从环境变量中读取 `TARGET_PRODUCT` 和 `TARGET_BUILD_VARIANT`
3. `envsetup.mk` 包含 `product_config.mk`，该文件查找并加载产品的 makefile（例如 `build/make/target/product/aosp_arm64.mk`）
4. 产品 makefile 使用 `inherit-product` 来引入基础配置
5. `board_config.mk` 定位并加载设备的 `BoardConfig.mk`
6. 所有解析后的变量随后可用于镜像组装，并通过 `soong.<TARGET_PRODUCT>.variables` 文件（例如，对于一个 `aosp_cf_x86_64_phone-trunk_staging-userdebug` lunch 组合，对应 `out/soong/soong.aosp_cf_x86_64_phone.variables`）作为 Soong 的输入

关键的变量解析发生在 `envsetup.mk` 中：

```makefile
# Read the product specs so we can get TARGET_DEVICE and other
# variables that we need in order to locate the output files.
include $(BUILD_SYSTEM)/product_config.mk

SDK_HOST_ARCH := x86
TARGET_OS := linux

# Some board configuration files use $(PRODUCT_OUT)
TARGET_OUT_ROOT := $(OUT_DIR)/target
TARGET_PRODUCT_OUT_ROOT := $(TARGET_OUT_ROOT)/product
PRODUCT_OUT := $(TARGET_PRODUCT_OUT_ROOT)/$(TARGET_DEVICE)

include $(BUILD_SYSTEM)/board_config.mk
```

**源文件：** `build/make/core/envsetup.mk`，第 349-368 行

这里计算了 `PRODUCT_OUT`——目标设备所有构建输出存放的目录。对于 `aosp_arm64`，它解析为 `out/target/product/generic_arm64/`。

### 2.3.8 `tapas` 与 `banchan` 命令

除了 `lunch` 之外，`envsetup.sh` 还提供了两个用于非捆绑构建的专用命令：

**`tapas` -- 构建非捆绑应用：**

```bash
# Build the Camera app for ARM64
tapas Camera arm64 eng

# Build multiple apps
tapas Camera Gallery arm64 userdebug
```

`tapas` 函数（`build/make/envsetup.sh`，第 674-743 行）配置非捆绑应用构建。它将 `TARGET_BUILD_APPS` 设置为指定的应用名称，告知构建系统只构建这些应用（及其依赖项），而不是整个平台。

**`banchan` -- 构建非捆绑 APEX：**

```bash
# Build the Wi-Fi APEX for ARM64
banchan com.android.wifi arm64 eng

# Build multiple APEXes
banchan com.android.wifi com.android.bt arm64 userdebug
```

`banchan` 函数（`build/make/envsetup.sh`，第 747-807 行）类似于 `tapas`，但专用于 APEX 模块。它使用 `module_arm64`（或适当的架构变体）作为产品，因为 APEX 在很大程度上是设备无关的。

这两个命令对于以下场景非常有用：

- Mainline 模块开发（在特定 APEX 上工作）
- AOSP 源码树中的应用开发
- 更快的构建（只构建所需内容）
- 测试单个模块的 CI/CD 流水线

### 2.3.9 `leftovers` 命令

`leftovers` 命令恢复你上一次的 `lunch` 选择：

```bash
function leftovers()
{
    ...
    local dot_leftovers="$(getoutdir)/.leftovers"
    ...
    local product release variant
    IFS=" " read -r product release variant < "$dot_leftovers"
    echo "$INFO: Loading previous lunch: $product $release $variant"
    lunch $product $release $variant
}
```

**源文件：** `build/make/envsetup.sh`，第 583-638 行

当你运行 `lunch` 时，它会将你的选择保存到 `out/.leftovers`。下次引入 `envsetup.sh` 时，你可以：

- 手动运行 `leftovers` 来恢复上一次选择
- 在你的 shell 配置文件中设置 `USE_LEFTOVERS=1` 以自动恢复

当你总是为同一目标构建且不想每次都输入完整的 lunch 命令时，这尤其有用。
## 2.4 Android.bp 模块定义（Module Definitions）

### 2.4.1 Blueprint 语言（The Blueprint Language）

`Android.bp` 文件使用一种简单的、声明式的语法，有意避免了条件语句和控制流。正如 Soong 的自述文件所述：

> "按照设计，Android.bp 文件非常简单。没有条件语句或控制流语句——任何复杂性都在用 Go 编写的构建逻辑中处理。"

**来源：** `build/soong/README.md`，第 27-28 行

这一设计决策将复杂性推入构建系统的 Go 代码中，使其能够得到恰当的测试和维护，而非分散在成千上万个构建文件里。

### 2.4.2 模块类型（Module Types）

AOSP 定义了数十种模块类型。最常用的有：

**C/C++ 模块类型（定义于 `build/soong/cc/`）：**

| 模块类型 | 用途 |
|-------------|---------|
| `cc_binary` | 原生可执行文件（Native executable） |
| `cc_library` | 原生共享库和/或静态库（Native shared and/or static library） |
| `cc_library_shared` | 仅共享库（.so） |
| `cc_library_static` | 仅静态库（.a） |
| `cc_library_headers` | 仅头文件库（Header-only library） |
| `cc_test` | 原生测试可执行文件（gtest） |
| `cc_benchmark` | 原生基准测试（google-benchmark） |
| `cc_defaults` | 供 cc 模块共享的默认配置 |
| `cc_prebuilt_binary` | 预构建原生二进制文件（Prebuilt native binary） |
| `cc_prebuilt_library_shared` | 预构建共享库（Prebuilt shared library） |

**Java/Kotlin 模块类型（定义于 `build/soong/java/`）：**

| 模块类型 | 用途 |
|-------------|---------|
| `java_library` | Java 库（.jar） |
| `java_library_static` | 静态 Java 库（Static Java library） |
| `android_library` | Android 库（aar） |
| `android_app` | Android 应用（APK） |
| `android_test` | Android 桩测试（Android instrumentation test） |
| `java_defaults` | 供 Java 模块共享的默认配置 |
| `java_sdk_library` | 带存根（stubs）的 SDK 库 |

**其他重要模块类型：**

| 模块类型 | 定义位置 | 用途 |
|-------------|-----------|---------|
| `apex` | `build/soong/apex/` | APEX 模块包（APEX module package） |
| `apex_key` | `build/soong/apex/` | APEX 签名密钥 |
| `rust_binary` | `build/soong/rust/` | Rust 可执行文件 |
| `rust_library` | `build/soong/rust/` | Rust 库 |
| `python_binary_host` | `build/soong/python/` | Python 主机工具（Python host tool） |
| `sh_binary` | `build/soong/sh/` | Shell 脚本二进制 |
| `genrule` | `build/soong/genrule/` | 自定义构建规则（Custom build rule） |
| `filegroup` | `build/soong/android/` | 源文件集合（Group of source files） |
| `prebuilt_etc` | `build/soong/etc/` | 安装到 /etc 的文件 |
| `bpf` | `build/soong/bpf/` | BPF 程序（BPF program） |
| `cipd_package` | `build/soong/android/cipd/` | 获取并安装特定版本的 CIPD 包（Android 17） |
| `android_filesystem_prebuilt` | `build/soong/filesystem/` | 将预构建的分区镜像（prebuilt partition image）包装为文件系统模块（Android 17） |

其中两种模块类型是 Android 17 新增的。`cipd_package` 将特定版本的 CIPD（Chrome Infrastructure Package Deployment，Chrome 基础设施包部署）包安装到构建中，通过一个可感知沙箱（sandbox-aware）的导出规则获取：

```go
type cipdPackage struct {
    PackagePath string `android:"arch_variant"`
    Version     string `android:"arch_variant"`
    Srcs        []string
}
```

**来源：** `build/soong/android/cipd/cipd_package.go`，第 37-39 行

`android_filesystem_prebuilt` 允许构建系统将一个已经构建好的分区镜像（erofs 或 ext4）作为一级文件系统模块使用，不是通过组装暂存文件（staged files），而是解包该镜像：

```go
type fsImagePrebuiltProperties struct {
    Image_file       string
    Map_file         string
    Symlinks         []string
    Symlink_defaults []string
}
```

**来源：** `build/soong/filesystem/prebuilt.go`，第 27-28 行

你可以通过运行以下命令，生成一份当前完整的模块类型及其属性列表：

```bash
m json-module-graph  # outputs module-info.json
```

### 2.4.3 `package` 模块

每个包含 `Android.bp` 文件的目录构成一个*包（package）*。你可以通过 `package` 模块控制包级别的设置：

```json
package {
    default_applicable_licenses: ["Android-Apache-2.0"],
    default_team: "trendy-team-setup-apps",
    default_visibility: ["//visibility:private"],
}
```

**来源：** `packages/apps/Settings/Android.bp`，第 1-4 行

`package` 模块没有 `name` 属性——其名称自动设为所在目录的路径。包级别的设置包括：

- `default_visibility`：控制哪些其他包可以看⻅本包中的模块。
- `default_applicable_licenses`：指定适用于本包中所有模块的许可证。
- `default_team`：负责本包的团队（用于代码归属追踪）。

### 2.4.4 `license` 模块

AOSP 要求所有模块都必须进行许可证声明。`license` 模块类型用于声明许可条款：

```json
license {
    name: "Android-Apache-2.0",
    visibility: ["//visibility:private"],
    license_kinds: [
        "SPDX-license-identifier-Apache-2.0",
        "legacy_unencumbered",
    ],
    license_text: [
        "NOTICE",
    ],
}
```

**来源：** `packages/apps/Settings/Android.bp`，第 8-17 行

这确保构建系统可以追踪每个二进制文件和库适用哪些许可证，从而实现自动合规检查。

### 2.4.5 `filegroup` 模块

文件组（Filegroups）提供了一种为源文件集合命名的方式，以便从其他模块中引用：

```json
filegroup {
    name: "wifi-framework-srcs",
    srcs: [
        ":framework-java-sources",
        ":service-java-sources",
        ":service-tests-sources",
    ],
}
```

**来源：** `packages/modules/Wifi/apex/Android.bp`，第 54-57 行

其他模块可以通过在其 `srcs` 或其他文件列表属性中使用 `:name` 语法来引用该文件组。

### 2.4.6 `genrule` 模块

`genrule` 模块类型运行任意命令来生成源文件：

```json
genrule {
    name: "SettingsLib-logtags",
    srcs: ["src/com/android/settingslib/logs/logtags.logtags"],
    out: ["com/android/settingslib/logs/EventLogTags.logtags"],
    tools: ["logtags"],
    cmd: "$(location logtags) -o $(genDir) $(in)",
}
```

**来源：** `packages/apps/Settings/Android.bp`，第 24-10 行

`genrule` 的关键属性：

- `tools`：命令所使用的主机工具（会解析为它们的输出路径）
- `tool_files`：额外的工具输入文件
- `srcs`：输入源文件
- `cmd`：要运行的命令。特殊变量：
  - `$(location <tool>)`：工具二进制文件的路径
  - `$(in)`：所有输入文件
  - `$(out)`：所有输出文件
  - `$(genDir)`：输出目录
- `out`：输出文件列表（相对于 genDir）

`gensrcs` 变体会针对每个输入文件运行一次命令，适用于批量转换。

### 2.4.7 示例演练：一个 C/C++ 模块

Soong 的自述文件包含一个典型示例：

```json
cc_binary {
    name: "gzip",
    srcs: ["src/test/minigzip.c"],
    shared_libs: ["libz"],
    stl: "none",
}
```

**来源：** `build/soong/README.md`，第 35-41 行

让我们来审视 C/C++ 模块的常用属性：

```json
cc_binary {
    name: "my_binary",
    srcs: ["main.cpp"],
    cflags: ["-Wall"],
    target: {
        android: {
            cflags: ["-DANDROID"],
        },
        host: {
            cflags: ["-DHOST"],
        },
    },
    arch: {
        arm64: {
            cflags: ["-DARM64"],
        },
        x86_64: {
            cflags: ["-DX86_64"],
        },
    },
}
```

`arch` 和 `target` 块就是 `Android.bp` 中条件逻辑的工作方式。不再使用 `if/else` 语句，而是将属性嵌套在架构或目标选择器（target selector）下，构建时构建系统会将这些属性与顶层属性合并。

### 2.4.8 示例演练：一个 Android 应用

以下是一个来自“设置”应用的真实示例：

```json
android_app {
    name: "Settings",
    defaults: [
        "settings-app-defaults",
        "enable-ambient-context",
    ],
    platform_apis: true,
    srcs: ["**/*.java"],
    exclude_srcs: [
        "src/**/Test*.java",
        "src/**/*Test.java",
    ],
    javac_shard_size: 50,
    static_libs: [
        "androidx-annotations_annotations",
        "settings-lib-kotlin",
    ],
    use_resource_processor: true,
    resource_dirs: ["res"],
}
```

**来源：** `packages/apps/Settings/Android.bp`，第 47-100+ 行

关键观察：

- **`defaults`** 从多个默认模块（defaults modules）中拉取共享配置。
- **`srcs`** 使用 glob 模式（`**/*.java`）递归匹配所有 Java 和 Kotlin 文件。
- **`exclude_srcs`** 从 glob 结果中移除特定文件。
- **`javac_shard_size`** 通过将源码拆分为每片 50 个文件来控制编译并行度。
- **`static_libs`** 列出将打包进输出的编译时依赖。
- **`use_resource_processor`** 启用 Android 资源处理。

### 2.4.9 示例演练：一个 APEX 模块

以下是 Wi-Fi APEX 模块：

```json
apex_defaults {
    name: "com.android.wifi-defaults",
    // ...
}

apex {
    name: "com.android.wifi",
    defaults: ["com.android.wifi-defaults"],
    manifest: "manifest.json",
    apps: ["WifiDialog"],
    jni_libs: ["libwifi_jni"],
    prebuilts: [
        "wifi-framework-prebuilt",
    ],
    bootclasspath_fragments: ["com.android.wifi-bc-fragment"],
    compat_configs: ["com.android.wifi-compat-config"],
}

apex_key {
    name: "com.android.wifi.key",
    public_key: "com.android.wifi.avbpubkey",
    private_key: "com.android.wifi.pem",
}
```

**来源：** `packages/modules/Wifi/apex/Android.bp`，第 21-79 行

此例展示了 APEX 模式：

- `apex_defaults` 定义共享配置
- `apex` 是实际生成 `.apex` 文件的模块
- `apex_key` 提供签名密钥
- APEX 捆绑了应用、JNI 库、预构建文件、启动类路径片段（bootclasspath fragments）以及兼容性配置

### 2.4.10 命名空间（Namespaces）

对于可能发生模块名称冲突的大型源码树，Soong 支持命名空间：

```json
soong_namespace {
    imports: [
        "external/libcxx",
        "hardware/google/pixel",
    ],
}
```

**来源：** `build/soong/README.md`，第 258-279 行

自述文件解释：“命名空间的名称即其目录的路径。” 名称解析首先检查模块自身的命名空间，然后按顺序搜索导入的命名空间，最后回退到全局命名空间。

### 2.4.11 可见性控制（Visibility Control）

模块可见性控制哪些其他模块可以依赖给定模块：

```json
cc_library {
    name: "libmy_private_lib",
    visibility: [":__subpackages__"],
    // ...
}
```

可见性系统支持多种模式：

| 模式 | 含义 |
|---------|---------|
| `["//visibility:public"]` | 任何人都可以使用此模块 |
| `["//visibility:private"]` | 仅限同一包内 |
| `["//some/package:__pkg__"]` | 仅限 `some/package` 中的模块 |
| `["//project:__subpackages__"]` | `project` 或其子包中的模块 |
| `[":__subpackages__"]` | 当前包的子包（简写形式） |

**来源：** `build/soong/README.md`，第 308-374 行

### 2.4.12 条件语句与选择语句（Select Statements）

`Android.bp` 文件有意缺少传统的条件语句。取而代之，Soong 提供了几种机制：

**架构选择器（Architecture selectors）**（`arch` 属性）：

```json
cc_library {
    name: "libfoo",
    arch: {
        arm: {
            srcs: ["arm_specific.c"],
        },
        x86: {
            srcs: ["x86_specific.c"],
        },
    },
}
```

**目标选择器（Target selectors）**（`target` 属性）：

```json
cc_library {
    name: "libbar",
    target: {
        android: {
            cflags: ["-DANDROID"],
        },
        host: {
            cflags: ["-DHOST"],
        },
    },
}
```

**选择语句（Select statements）**（较新的机制）：

```json
cc_library {
    name: "libbaz",
    srcs: select(soong_config_variable("board", "uses_qcom_display"), {
        "true": ["qcom_display.cpp"],
        default: [],
    }),
}
```

Soong 的自述文件推荐使用选择语句，而非较旧的 `soong_config_module_type` 机制：

> “选择语句是一种支持条件逻辑的新机制，编写和维护更简单，减少了样板代码。建议使用选择语句，而不是 soong_config_module_type。”

**来源：** `build/soong/README.md`，第 444-448 行

**Soong 配置变量（Soong config variables）**（用于厂商模块）：

```json
soong_config_module_type {
    name: "vendor_cc_defaults",
    module_type: "cc_defaults",
    config_namespace: "vendor",
    variables: ["debuggable"],
    properties: ["cflags"],
}

vendor_cc_defaults {
    name: "my_vendor_defaults",
    soong_config_variables: {
        debuggable: {
            cflags: ["-DDEBUG"],
        },
    },
}
```

这些变量从 `BoardConfig.mk` 中设置：

```makefile
$(call add_soong_config_namespace,vendor)
$(call add_soong_config_var_value,vendor, debuggable, true)
```

**来源：** `build/soong/README.md`，第 452-568 行

### 2.4.13 `bpfmt` 格式化器（Formatter）

Soong 包含一个针对 `Android.bp` 文件的规范化格式化器：

```bash
# Format a single file
bpfmt -w Android.bp

# Format all Android.bp files in the tree
bpfmt -w $(find . -name 'Android.bp')
```

规范化格式使用 4 空格缩进，多元素列表的每个元素后换行，并始终包含尾随逗号。

### 2.4.14 将 `Android.mk` 转换为 `Android.bp`

`androidmk` 工具负责第一轮转换：

```bash
androidmk Android.mk > Android.bp
```

引用自述文件中的描述：

> “该工具转换变量、模块、注释和部分条件语句，但任何自定义的 Makefile 规则、复杂的条件语句或额外的包含，都必须手动转换。”

**来源：** `build/soong/README.md`，第 389-399 行

---
## 2.5 构建图

### 2.5.1 构建命令：`m`、`mm`、`mmm`

`lunch` 之后，您可以借助 `m`、`mm` 或 `mmm` 命令来驱动构建。
这些是位于 `build/soong/bin/` 下的 shell 脚本：

**`m`——从源码树顶层开始构建：**

```bash
#!/bin/bash
source $(cd $(dirname $BASH_SOURCE) &> /dev/null && pwd)/../../make/shell_utils.sh
require_top
_wrap_build "$TOP/build/soong/soong_ui.bash" --build-mode --all-modules \
  --dir="$(pwd)" "$@"
exit $?
```

**源文件：** `build/soong/bin/m`

**`mm`——构建当前目录下的模块：**

```bash
#!/bin/bash
source $(cd $(dirname $BASH_SOURCE) &> /dev/null && pwd)/../../make/shell_utils.sh
require_top
_wrap_build "$TOP/build/soong/soong_ui.bash" --build-mode --modules-in-a-dir \
  --dir="$(pwd)" "$@"
exit $?
```

**源文件：** `build/soong/bin/mm`

**`mmm`——构建指定目录下的模块：**

```bash
#!/bin/bash
source $(cd $(dirname $BASH_SOURCE) &> /dev/null && pwd)/../../make/shell_utils.sh
require_top
_wrap_build "$TOP/build/soong/soong_ui.bash" --build-mode --modules-in-dirs \
  --dir="$(pwd)" "$@"
exit $?
```

**源文件：** `build/soong/bin/mmm`

这三个命令最终都会以不同的 `--build-mode` 标志交给 `soong_ui.bash` 处理。
核心区别如下：

| 命令 | 作用范围 | 示例 |
|---------|-------|---------|
| `m` | 整个源码树 | `m` 或 `m droid` 或 `m Settings` |
| `mm` | 仅当前目录 | `cd frameworks/base && mm` |
| `mmm` | 指定的一个或多个目录 | `mmm packages/apps/Settings` |

您也可以向 `m` 传入具体的模块名称：

```bash
# Build specific modules
m Settings framework-minus-apex services

# Build a specific image
m systemimage

# "droid" is the default target -- builds everything
m droid

# Build nothing (just run the build system setup)
m nothing
```

### 2.5.2 构建管线

一次完整的构建会经历多个阶段：

```mermaid
graph TB
    subgraph "Phase 1: Bootstrap"
        A[soong_ui.bash] --> B["Compile soong_ui<br/>via microfactory"]
        B --> C[Execute soong_ui]
    end

    subgraph "Phase 2: Soong"
        C --> D["Parse all Android.bp<br/>files in tree"]
        D --> E["Run mutators<br/>arch, apex, etc."]
        E --> F["Generate<br/>out/soong/build.ninja"]
    end

    subgraph "Phase 3: Kati"
        C --> G["Run Kati on<br/>Android.mk files"]
        G --> H["Process product config<br/>PRODUCT_PACKAGES, etc."]
        H --> I["Generate<br/>out/build-product.ninja"]
    end

    subgraph "Phase 4: Ninja"
        F --> J[Combine ninja files]
        I --> J
        J --> K["Execute Ninja<br/>parallel compilation"]
    end

    subgraph "Phase 5: Image Assembly"
        K --> L["Compile sources<br/>C/C++, Java, Rust, etc."]
        L --> M["Link binaries<br/>and libraries"]
        M --> N["Package APKs<br/>and APEXes"]
        N --> O["Build filesystem<br/>images"]
    end

    subgraph "Output"
        O --> P[system.img]
        O --> Q[vendor.img]
        O --> R[boot.img]
        O --> S[super.img]
        O --> T[userdata.img]
    end

    style A fill:#4a90d9,color:#fff
    style D fill:#50b848,color:#fff
    style G fill:#e8a838,color:#fff
    style K fill:#d94a4a,color:#fff
    style O fill:#9b59b6,color:#fff
```

### 2.5.3 Ninja：底层构建执行器

Soong 和 Kati 实际上都不执行任何编译工作，它们是 **构建图生成器**——输出 Ninja 格式的清单文件。随后由底层 **构建执行器** 读取该清单并完成实际工作。历史上该执行器是 **Ninja**；从 Android 17 开始，默认执行器变为 **Siso**（见 2.5.7 节），它读取同样的 `.ninja` 清单，但增加了原生的远程执行和缓存支持。本节讨论的清单格式和图执行模型对二者均适用。

Ninja 由 Google 的 Evan Martin 专为 Chrome/Chromium 的构建而创建。它的设计目标只有一个：尽快执行构建图。与 Make 不同，Ninja 不负责发现或计算构建图——它依赖预先计算好的 `.ninja` 文件，并简单地执行它。

Ninja 专为速度而设计：

- 读取一个描述所有构建边（规则及其依赖）的 `.ninja` 文件
- 确定最小的过时目标集合（通过文件时间戳）
- 在遵循依赖顺序的前提下并行执行构建命令
- 提供紧凑的实时进度展示
- 启动速度极快（即使大型构建也能在亚秒级完成）

#### Ninja 文件格式

Ninja 文件由规则和构建边组成：

```ninja
# Rule definition: how to compile a C file
rule cc
  command = clang -c $cflags -o $out $in
  description = CC $out

# Build edge: apply the rule to specific files
build out/obj/foo.o: cc src/foo.c
  cflags = -Wall -O2

# Another rule: linking
rule link
  command = clang -o $out $in $ldflags
  description = LINK $out

# Build edge: link object files into a binary
build out/bin/myapp: link out/obj/foo.o out/obj/bar.o
  ldflags = -lm
```

由 Soong 和 Kati 生成的 Ninja 文件非常庞大——针对完整 AOSP 构建的合并文件可达数百 MiB。

合并后的 Ninja 文件生成于：
```
out/combined-<TARGET_PRODUCT>.ninja
```

您可以使用 Ninja 内置工具检视构建图：

```bash
# Show all commands needed to build a target
prebuilts/build-tools/linux-x86/bin/ninja \
  -f out/combined-aosp_arm64.ninja \
  -t commands out/target/product/generic_arm64/system.img

# Show the dependency graph for a target
ninja -f out/combined-aosp_arm64.ninja -t graph libcutils > deps.dot

# Show build rules for a specific output
ninja -f out/combined-aosp_arm64.ninja -t query <output-file>
```

`envsetup.sh` 中的 `showcommands` 函数提供了一个便利包装：

```bash
# Show all commands Ninja would run
showcommands <target>
```

### 2.5.4 输出目录

所有构建产物均放置在 `out/` 目录（或通过 `$OUT_DIR` 覆盖的路径）下：

```
out/
  .module_paths/              <-- Module path cache
  soong/
    .intermediates/           <-- Soong intermediate outputs
    build.ninja               <-- Soong-generated ninja file
    docs/                     <-- Generated documentation
  target/
    product/
      <device>/               <-- Device-specific outputs
        android-info.txt      <-- Device metadata
        boot.img              <-- Kernel + ramdisk
        dtbo.img              <-- Device Tree Blob Overlay
        init_boot.img         <-- Init boot image (Android 13+)
        obj/                  <-- Native object files
        ramdisk.img           <-- Root filesystem ramdisk
        super.img             <-- Dynamic partitions container
        system/               <-- Staged system partition contents
        system.img            <-- System partition image
        userdata.img          <-- User data partition image
        vendor/               <-- Staged vendor partition contents
        vendor.img            <-- Vendor partition image
        vendor_boot.img       <-- Vendor boot image
        product.img           <-- Product partition image
        system_ext.img        <-- System extension partition image
        recovery.img          <-- Recovery image
        vbmeta.img            <-- Verified Boot metadata
        symbols/              <-- Unstripped binaries (for debugging)
        testcases/            <-- Test binaries
  host/
    linux-x86/                <-- Host tools built during the build
      bin/                    <-- Host binaries (adb, fastboot, etc.)
      testcases/              <-- Host test cases
  combined-<product>.ninja    <-- Combined ninja manifest
  build-<product>.ninja       <-- Kati-generated ninja manifest
  verbose.log.gz              <-- Build log (if enabled)
  error.log                   <-- Error log
  dist/                       <-- Distribution artifacts
```

`out/target/product/<device>/` 中的关键镜像如下：

| 镜像 | 用途 |
|-------|---------|
| `system.img` | Android 核心系统（框架、应用、库） |
| `vendor.img` | 硬件相关的硬件抽象层（HAL）和固件 |
| `boot.img` | 内核 + 通用 ramdisk |
| `vendor_boot.img` | 与vendor 相关的 ramdisk |
| `init_boot.img` | 通用 ramdisk（Android 13+，通用内核镜像 GKI） |
| `super.img` | 动态分区容器（容纳 system、vendor、product 等） |
| `userdata.img` | 初始用户数据分区 |
| `product.img` | 产品专属定制内容 |
| `system_ext.img` | 系统扩展（OEM 对 system 分区的补充） |
| `recovery.img` | 恢复模式镜像 |
| `vbmeta.img` | Android 验证启动 (AVB) 元数据 |
| `dtbo.img` | 设备树二进制叠加层 (DTBO) |

### 2.5.5 Soong 中间文件目录

`out/soong/.intermediates/` 目录用于存放 Soong 生成的中间构建产物。每个模块都有自己的子目录，按模块在源码树中的路径组织：

```
out/soong/.intermediates/
  frameworks/base/core/java/
    framework-minus-apex/
      android_common/
        javac/          <-- Java compilation outputs
        dex/            <-- DEX conversion outputs
        combined/       <-- Combined JAR
  external/zlib/
    libz/
      android_arm64_armv8-a_shared/   <-- Device shared lib variant
        libz.so
      android_arm64_armv8-a_static/   <-- Device static lib variant
        libz.a
      linux_glibc_x86_64_shared/      <-- Host shared lib variant
        libz.so
  packages/apps/Settings/
    Settings/
      android_common/
        Settings.apk
```

目录结构反映了由 mutator 创建的 **模块变体**。一个普通 `cc_library` 如 `libz` 可能拥有多个变体：

- `android_arm64_armv8-a_shared`：面向 ARM64 设备的共享库
- `android_arm64_armv8-a_static`：面向 ARM64 设备的静态库
- `linux_glibc_x86_64_shared`：面向 Linux x86_64 主机的共享库
- 还可能涉及 sanitizer、APEX 变体等更多情况

该目录可能变得非常庞大（一次完整构建可达 100+ GiB）。`m clean` 命令会删除整个 `out/` 目录。

### 2.5.6 动态分区与 `super.img`

现代 Android（10 以上）使用 **动态分区**：不再使用固定大小的独立分区，而是用一个单一的 `super.img` 包含一个逻辑卷管理器，可以动态地向 system、vendor、product 等分区分配合适的空间。相关配置在 `BoardConfig.mk` 中：

```makefile
# From device/generic/goldfish/board/BoardConfigCommon.mk:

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

# 8G
BOARD_EMULATOR_DYNAMIC_PARTITIONS_SIZE ?= 8589934592
```

**源文件：** `device/generic/goldfish/board/BoardConfigCommon.mk`，第 44–72 行

### 2.5.7 Siso：Android 17 中的默认构建执行器

Android 17 将默认的底层构建执行器从 Ninja 切换为 **Siso**。Siso 是 Ninja 的直接替代品，由 Chromium 构建团队开发，能够消费 Soong 和 Kati 生成的同一套 `.ninja` 清单，但额外提供原生的远程执行支持、内容可寻址缓存以及基于 Starlark 的配置层。执行器的选择逻辑位于 `soong_ui` 中：

`build/soong/ui/build/config.go` 中的默认执行器选择：

```go
// Which builder are we using?
type ninjaCommandType int

const (
    _ = iota
    NINJA_NINJA
    NINJA_N2
    NINJA_SISO
    NINJA_NINJAGO
)

var NINJA_DEFAULT ninjaCommandType = NINJA_SISO
```

**源文件：** `build/soong/ui/build/config.go`，第 61–72 行

`soong_ui` 从环境变量 `SOONG_NINJA` 中挑选执行器，若未设置则回退到 `NINJA_DEFAULT`（即 Siso）：

```go
switch os.Getenv("SOONG_NINJA") {
case "ninja":
    ret.ninjaCommand = NINJA_NINJA
case "n2":
    ret.ninjaCommand = NINJA_N2
case "siso":
    ret.ninjaCommand = NINJA_SISO
case "ninjago":
    ret.ninjaCommand = NINJA_NINJAGO
default:
    ret.ninjaCommand = NINJA_DEFAULT
}
```

**源文件：** `build/soong/ui/build/config.go`，第 328–339 行

因此 `SOONG_NINJA=ninja m` 会重新选用经典 Ninja，而未设置 `SOONG_NINJA` 时即默认使用 Siso。（在某些 CI 构建器使用的较旧 macOS 版本上，`soong_ui` 仍会回退到 Ninja。）

Siso 二进制文件本身作为预构建件签入在 `prebuilts/siso/` 下（每个主机一个二进制：`prebuilts/siso/linux-x86/siso`、`prebuilts/siso/linux-arm64/siso`、`prebuilts/siso/darwin-x86/siso`），由 `prebuilts/siso/siso.versions` 中的 CIPD 版本锁定。`soong_ui` 通过 `configImpl.SisoBin()` 来解析二进制路径：

```go
func (c *configImpl) SisoBin() string {
    // TODO(b/374176257): remove this once Siso is built from source.
    return filepath.Join("prebuilts/siso", c.HostPrebuiltTag(), "siso")
}
```

**源文件：** `build/soong/ui/build/config.go`，第 2061–2064 行

当运行 Siso 时，`soong_ui` 会将其指向一个 Starlark 配置树，该配置描述了每个 Ninja 规则应如何进行远程执行处理。官方的配置位于 `build/soong/siso_config/`（`main.star`，以及语言特定的 `clang.star`、`java.star` 和 `rust.star`）：

> “此目录告知 Siso 如何处理各种 Ninja 规则的 RBE（Remote Build Execution）。它为 AOSP 中受支持的项目提供使用 RBE 所需的配置，既可通过 `rewrapper`，也可通过 Siso 原生的 RBE 支持。”

**源文件：** `build/soong/siso_config/README.md`，第 1–5 行

对日常构建而言，最直接的影响是 `m` 的行为与之前完全一致——执行器只是一个实现细节——但本地 Siso 构建可以透明地复用缓存过的动作，并在配置好后将工作分发到远程后端，无需之前 Ninja 路径所需的单独 `rbesetup.sh` 步骤。

`soong_ui` 中的构建执行器选择流程：

```mermaid
graph TB
    M["m / soong_ui.bash"] --> CFG["soong_ui reads SOONG_NINJA"]
    CFG -->|"unset (default)"| SISO["NINJA_SISO<br/>prebuilts/siso/&lt;host&gt;/siso"]
    CFG -->|"SOONG_NINJA=ninja"| NINJA["NINJA_NINJA<br/>prebuilts/build-tools ninja"]
    SISO --> CONF["build/soong/siso_config/*.star<br/>RBE + cache config"]
    SISO --> MAN["combined .ninja manifest"]
    NINJA --> MAN
    MAN --> OUT["compiled artifacts + images"]

    style M fill:#4a90d9,color:#fff
    style SISO fill:#50b848,color:#fff
    style NINJA fill:#e8a838,color:#fff
    style OUT fill:#d94a4a,color:#fff
```

### 2.5.8 构建过程中的只读源码树

Android 17 构建运行时，源码树以只读方式挂载。`soong_ui` 默认在一个 `nsjail` 沙箱（`prebuilts/build-tools/linux-x86/bin/nsjail`）内执行构建，并以只读标志绑定挂载源代码目录。该标志由 `SandboxConfig.SrcDirMountFlag()` 返回，除非显式将源码目录设为可写，否则返回 nsjail 的 `-R`（只读）绑定挂载；若设为可写则返回 `-B`（`build/soong/ui/build/sandbox_config.go`，第 31–37 行，在 `build/soong/ui/build/sandbox_linux.go` 中使用）。此外，Kati 在运行时带有 `--werror_writable`，因此在产品配置过程中对只读目录的写入会被视为硬错误而非警告（`build/soong/ui/build/kati.go`，第 145–146 行）。

这样设计的意图是让构建仅将输出写入 `out/`。某些需要更新签入文件的步骤（例如 `m update-api`）会将生成的文件构建到 `out/` 下，待沙箱构建完成后由 `soong_ui` 将它们复制回源码树（`build/soong/ui/build/update_api.go`，第 25–30 行）。在构建运行期间尝试修改源码会导致文件系统错误。Ninja 能识别内核给出的“Read-only file system”消息并打印相应提示（`build/soong/ui/status/ninja.go`，第 326–330 行）：

1. 将文件直接生成在可读写的 `out/` 下（推荐方式）。
2. 通过 `BUILD_BROKEN_SRC_DIR_RW_ALLOWLIST := <path> ...` 使部分源码树可读写（不推荐）。
3. 通过 `BUILD_BROKEN_SRC_DIR_IS_WRITABLE := true` 使整个源码树可读写（强烈不推荐）。

前两种方式会通过 `BoardConfig`/`dumpvars` 传递到 `SetSrcDirIsRO()` 和 `SetSrcDirRWAllowlist()`（`build/soong/ui/build/config.go`，第 807–808 行），这样确实需要在配置期间写入源码树的设备可以选择退出，代价是失去“干净检出始终干净”的保证。
## 2.6 产品配置（Product Configuration）

### 2.6.1 产品配置层次结构（The Product Configuration Hierarchy）

一个 AOSP 产品通过 Make 文件层次结构定义，这些文件指定要安装哪些软件包、设置哪些属性以及如何配置板载硬件。该层次结构从通用流向特定：

```mermaid
graph TB
    subgraph "Generic (build/make/target/product/)"
        BASE[base.mk]
        BS[base_system.mk]
        BSE[base_system_ext.mk]
        BV[base_vendor.mk]
        BP[base_product.mk]
        C64[core_64_bit.mk]
        GS[generic_system.mk]
        AOSP[aosp_arm64.mk]

        BASE --> BS
        BASE --> BSE
        BASE --> BV
        BASE --> BP
        C64 --> AOSP
        GS --> AOSP
    end

    subgraph "Device-specific (device/)"
        DEV[device/generic/goldfish/]
        AP[AndroidProducts.mk]
        PROD[product/*.mk]
        BOARD[board/BoardConfigCommon.mk]
        BDEV[board/emu64a/BoardConfig.mk]

        DEV --> AP
        DEV --> PROD
        DEV --> BOARD
        BOARD --> BDEV
    end

    AOSP -->|inherit-product| GS
    AOSP -->|inherit-product| C64

    style BASE fill:#4a90d9,color:#fff
    style AOSP fill:#50b848,color:#fff
    style DEV fill:#e8a838,color:#fff
```

### 2.6.2 `inherit-product` 机制

`inherit-product` 函数是产品配置的骨干。它包含另一个产品 makefile 并继承其所有变量设置：

```makefile
$(call inherit-product, $(SRC_TARGET_DIR)/product/core_64_bit.mk)
```

这类似于面向对象编程中的类继承。继承链可以很深——一个典型的产品 makefile 可能会从 5 到 10 个其他 makefile 继承，每个 makefile 都会添加或覆盖特定设置。

关于 `inherit-product` 的重要规则：

- 像 `PRODUCT_PACKAGES` 这样的变量会*追加*，而不是覆盖。
- 像 `PRODUCT_NAME` 这样的变量会被最后的赋值*覆盖*。
- `inherit-product` 的调用顺序会影响覆盖行为。
- `inherit-product-if-exists` 是一个变体，如果文件不存在则静默跳过（对于可选的供应商组件很有用）。

继承模式遵循分层方法：

```mermaid
graph BT
    base["base.mk<br/>Core packages"]
    sys["base_system.mk<br/>System partition"]
    sext["base_system_ext.mk<br/>System_ext partition"]
    vend["base_vendor.mk<br/>Vendor partition"]
    prod["base_product.mk<br/>Product partition"]
    core64["core_64_bit.mk<br/>64-bit arch"]
    gsys["generic_system.mk<br/>GSI config"]
    handheld["handheld_system.mk<br/>Phone/tablet features"]
    tele["telephony_system.mk<br/>Telephony support"]
    aosp["aosp_arm64.mk<br/>Final product"]

    base --> sys
    base --> sext
    base --> vend
    base --> prod
    sys --> gsys
    sext --> gsys
    handheld --> gsys
    tele --> gsys
    gsys --> aosp
    core64 --> aosp
    vend --> aosp
    prod --> aosp

    style aosp fill:#50b848,color:#fff
    style base fill:#4a90d9,color:#fff
    style gsys fill:#e8a838,color:#fff
```

### 2.6.3 `build/make/target/product/` 中的产品 Makefile

该目录包含真实设备产品所继承的通用产品定义。关键文件：

| File | Purpose |
|------|---------|
| `base.mk` | 继承所有基本分区 makefile |
| `base_system.mk` | 定义基本系统软件包（PRODUCT_PACKAGES） |
| `base_system_ext.mk` | 定义基本 system_ext 软件包 |
| `base_vendor.mk` | 定义基本供应商软件包 |
| `base_product.mk` | 定义基本产品软件包 |
| `core_64_bit.mk` | 启用 64 位架构支持 |
| `core_64_bit_only.mk` | 仅 64 位（不支持 32 位） |
| `generic_system.mk` | 通用系统映像（GSI）配置 |
| `aosp_arm64.mk` | 适用于 ARM64 的 AOSP 产品 |
| `aosp_x86_64.mk` | 适用于 x86_64 的 AOSP 产品 |
| `aosp_riscv64.mk` | 适用于 RISC-V 64 的 AOSP 产品 |

`base.mk` 文件是一个简单的聚合器：

```makefile
# This makefile is suitable to inherit by products that don't need to be
# split up by partition.
$(call inherit-product, $(SRC_TARGET_DIR)/product/base_system.mk)
$(call inherit-product, $(SRC_TARGET_DIR)/product/base_system_ext.mk)
$(call inherit-product, $(SRC_TARGET_DIR)/product/base_vendor.mk)
$(call inherit-product, $(SRC_TARGET_DIR)/product/base_product.mk)
```

**来源：** `build/make/target/product/base.mk`，第 17-23 行

`base_system.mk` 文件定义了 PRODUCT_PACKAGES —— 安装到系统分区的软件包。这是一个非常长的列表（数百个条目），包含 Android 的基本组件：

```makefile
# Base modules and settings for the system partition.
PRODUCT_PACKAGES += \
    abx \
    aconfigd-system \
    adbd_system_api \
    aflags \
    am \
    android.hidl.base-V1.0-java \
    android.hidl.manager-V1.0-java \
    android.system.suspend-service \
    android.test.base \
    android.test.mock \
    android.test.runner \
    apexd \
    ...
    com.android.adbd \
    com.android.adservices \
    com.android.appsearch \
    com.android.bt \
    com.android.conscrypt \
    com.android.i18n \
    com.android.media \
    com.android.media.swcodec \
    com.android.wifi \
    ...
    framework \
    framework-graphics \
    ...
```

**来源：** `build/make/target/product/base_system.mk`，第 18-100+ 行

请注意，许多 APEX 模块（`com.android.wifi`、`com.android.media` 等）直接列在 `PRODUCT_PACKAGES` 中。它们被视为第一类可安装软件包。

### 2.6.4 一个具体产品：`aosp_arm64`

`aosp_arm64.mk` 产品定义展示了所有部分如何组合在一起：

```makefile
# The system image of aosp_arm64-userdebug is a GSI for the devices with:
# - ARM 64 bits user space
# - 64 bits binder interface
# - system-as-root
# - VNDK enforcement
# - compatible property override enabled

#
# All components inherited here go to system image
#
$(call inherit-product, $(SRC_TARGET_DIR)/product/core_64_bit.mk)
$(call inherit-product, $(SRC_TARGET_DIR)/product/generic_system.mk)

# Enable mainline checking for exact this product name
ifeq (aosp_arm64,$(TARGET_PRODUCT))
PRODUCT_ENFORCE_ARTIFACT_PATH_REQUIREMENTS := relaxed
endif

#
# All components inherited here go to system_ext image
#
$(call inherit-product, $(SRC_TARGET_DIR)/product/handheld_system_ext.mk)
$(call inherit-product, $(SRC_TARGET_DIR)/product/telephony_system_ext.mk)

# pKVM
$(call inherit-product-if-exists, \
  packages/modules/Virtualization/apex/product_packages.mk)

#
# All components inherited here go to product image
#
$(call inherit-product, $(SRC_TARGET_DIR)/product/aosp_product.mk)

#
# All components inherited here go to vendor or vendor_boot image
#
$(call inherit-product, $(SRC_TARGET_DIR)/board/generic_arm64/device.mk)
AB_OTA_UPDATER := true
AB_OTA_PARTITIONS ?= system

#
# Special settings for GSI releasing
#
ifeq (aosp_arm64,$(TARGET_PRODUCT))
MODULE_BUILD_FROM_SOURCE ?= true
$(call inherit-product, $(SRC_TARGET_DIR)/product/gsi_release.mk)
PRODUCT_SOONG_DEFINED_SYSTEM_IMAGE := aosp_system_image
USE_SOONG_DEFINED_SYSTEM_IMAGE := true
endif

PRODUCT_NAME := aosp_arm64
PRODUCT_DEVICE := generic_arm64
PRODUCT_BRAND := Android
PRODUCT_MODEL := AOSP on ARM64
PRODUCT_NO_BIONIC_PAGE_SIZE_MACRO := true
```

**来源：** `build/make/target/product/aosp_arm64.mk`

需要注意的关键点：

1. **按分区组织的继承：** 注释清楚地标明哪些被继承的 makefile 对哪个分区做出贡献（system、system_ext、product、vendor）。
2. **`inherit-product`：** `$(call inherit-product, ...)` 函数包含另一个产品 makefile 并继承其变量设置。
3. **`PRODUCT_NAME`：** 在 lunch 组合中使用的最终产品名称。
4. **`PRODUCT_DEVICE`：** 设备名称，确定了使用哪个 `BoardConfig.mk`。

### 2.6.5 关键 PRODUCT_* 变量

| Variable | Purpose | Example |
|----------|---------|---------|
| `PRODUCT_NAME` | 产品名称 | `aosp_arm64` |
| `PRODUCT_DEVICE` | 设备名称（匹配 `device/<vendor>/<name>/`） | `generic_arm64` |
| `PRODUCT_BRAND` | 品牌字符串 | `Android` |
| `PRODUCT_MODEL` | 型号字符串 | `AOSP on ARM64` |
| `PRODUCT_PACKAGES` | 要安装的模块列表 | `Settings framework ...` |
| `PRODUCT_COPY_FILES` | 要复制到映像中的文件 | `src:dest` 对 |
| `PRODUCT_PROPERTY_OVERRIDES` | 要设置的系统属性 | `ro.foo=bar` |
| `PRODUCT_BOOT_JARS` | BOOTCLASSPATH 中的 Jar 文件 | `framework core-oj ...` |
| `PRODUCT_SOONG_NAMESPACES` | 要暴露给 Make 的 Soong 命名空间 | `hardware/google/pixel` |
| `PRODUCT_ENFORCE_ARTIFACT_PATH_REQUIREMENTS` | 强制执行路径约定 | `relaxed` 或 `true` |
| `PRODUCT_MANIFEST_FILES` | 设备清单片段 | VINTF 清单路径 |

### 2.6.6 PRODUCT_COPY_FILES

`PRODUCT_COPY_FILES` 变量将文件从源代码树复制到输出映像中的特定路径：

```makefile
PRODUCT_COPY_FILES += \
    device/generic/goldfish/data/etc/config.ini:config.ini \
    device/generic/goldfish/display_settings.xml:$(TARGET_COPY_OUT_VENDOR)/etc/display_settings.xml \
    frameworks/native/data/etc/android.hardware.wifi.xml:$(TARGET_COPY_OUT_VENDOR)/etc/permissions/android.hardware.wifi.xml
```

格式为 `source:destination`，其中 `destination` 相对于 `PRODUCT_OUT`。`TARGET_COPY_OUT_*` 变量帮助将文件放置到正确的分区：

| Variable | Expands To | Partition |
|----------|-----------|-----------|
| `TARGET_COPY_OUT_SYSTEM` | `system` | System 分区 |
| `TARGET_COPY_OUT_VENDOR` | `vendor` | Vendor 分区 |
| `TARGET_COPY_OUT_PRODUCT` | `product` | Product 分区 |
| `TARGET_COPY_OUT_SYSTEM_EXT` | `system_ext` | System 扩展分区 |
| `TARGET_COPY_OUT_ODM` | `odm` | ODM 分区 |

### 2.6.7 PRODUCT_PROPERTY_OVERRIDES

系统属性（`ro.*`、`persist.*` 等）通过产品配置设置：

```makefile
PRODUCT_PROPERTY_OVERRIDES += \
    ro.hardware.egl=mesa \
    ro.opengles.version=196610 \
    debug.hwui.renderer=skiagl \
    persist.sys.dalvik.vm.lib.2=libart.so
```

这些最终会出现在设备上的各种 `build.prop` 或 `default.prop` 文件中。

### 2.6.8 发布配置（Release Configuration）

AOSP 构建系统具有通过 `build/release/` 管理的发布配置机制。该系统在 Android 17 中已成熟为主要配置层，允许不同的“发布”（例如 `trunk_staging`、`eng`、`userdebug`、`user` 和带日期的 `mainline_2026_NN` 配置）控制功能标志和配置变体，而无需更改产品 makefile。

发布被指定为 `lunch` 的第二个参数：

```bash
lunch aosp_arm64 trunk_staging eng
#                ^^^^^^^^^^^^^^^
#                release config
```

可用的发布配置是 `build/release/release_configs/` 下的 `*.textproto` 文件。在 `android17-release` 上，这些包括 `trunk_staging`、`eng`、`userdebug`、`user`，带日期的 `mainline_2026_01`...`mainline_2026_04` mainline 配置，以及每季度的设备配置（`ap2a`、`ap3a`、`ap4a`、`bp1a`...`bp4a`、`cp1a`、`cp2a`）。每个配置都很小——它命名了它引入的 aconfig 值集及其配置类型：

```
name: "trunk_staging"
aconfig_value_sets: "aconfig_value_set-platform_build_release-trunk_staging"
release_config_type: RELEASE_CONFIG
```

**来源：** `build/release/release_configs/trunk_staging.textproto`

发布范围的构建标志在 `build/release/` 下声明并赋值。例如，平台版本本身现在是一个发布标志，而不是硬编码的 Make 变量——在 `trunk_staging` 上，它解析为 API 级别 37，代号 `Baklava`：

```
name:  "RELEASE_PLATFORM_SDK_VERSION"
value:  {
  string_value:  "37"
}
```

**来源：** `build/release/flag_values/trunk_staging/RELEASE_PLATFORM_SDK_VERSION.textproto`

`build/release/` 下的目录布局将声明与值分开：

| Path | Purpose |
|------|---------|
| `release_configs/*.textproto` | 每个发布配置一个文件（包含值集 + 类型） |
| `flag_declarations/` | `RELEASE_*` 构建标志声明（名称、类型、默认值） |
| `flag_values/<release>/` | 每个发布对这些标志的覆盖 |
| `aconfig/` | 连接到发布配置的 aconfig 值集 |
| `build_config/*.scl` | Starlark 构建配置快照（例如最终确定的 API 级别） |
| `release_config_map.textproto` | 将发布名称映射到其配置源 |

发布配置由专用的 Go 工具 `release_config` 解析，`soong_ui.bash` 将其与 `soong_ui` 一起引导启动：

```bash
soong_build_go release-config android/soong/cmd/release_config/release_config
```

**来源：** `build/soong/soong_ui.bash`

它的源代码位于 `build/soong/cmd/release_config/`，该目录还提供了用于查询和编辑标志值的 `build_flag` 命令，以及当发布最终确定时使用的 `finalize-platform`/`finalize-release-configs` 助手（代号切换为 `REL` 且 SDK 编号被锁定）。

**来源：** `build/soong/cmd/release_config/release_config/main.go`

Android 从 Android 17 开始发布的 **Canary** 发布渠道是发布流程的变更，而不是构建系统的产物。它用持续渠道取代了旧的开发者预览版：构建版本会以滚动方式从主干切出，并交付给可刷机设备和模拟器，因此最新的开发中平台始终可用，无需等待编号预览版发布。这些都不会显示为新的发布配置。在 `build/release/release_configs/` 中没有 `canary`（或 `next`）文件；该目录包含 `trunk_staging`、`eng`/`user`/`userdebug` 构建变体、带日期的 `mainline_2026_NN` 配置以及每季度设备配置（`ap2a`、`ap3a`、`bp1a` 等）。`CANARY` 一词确实出现在两个不相关的地方：作为预览代号映射到 `build/soong/android/api_levels.go` 中的 API 级别 10000，以及出现在 `cp2a` 发布配置的 `RELEASE_PLATFORM_VERSION_KNOWN_CODENAMES` 值列表中（`trunk_staging` 列表以 `Baklava` 结尾，不包括它）。两者都不是你可以传递给 `lunch` 的发布配置。对于源代码构建，有效的主干配置仍然是 `trunk_staging`；Canary 渠道是预构建的滚动映像到达测试人员的方式，叠加在第 3 章描述的相同主干稳定模型之上。

### 2.6.9 设备配置：Goldfish（模拟器）

goldfish 模拟器设备定义在 `device/generic/goldfish/` 中。它的 `AndroidProducts.mk` 列出了可用产品：

```makefile
PRODUCT_MAKEFILES := \
    $(LOCAL_DIR)/64bitonly/product/sdk_phone64_x86_64.mk \
    $(LOCAL_DIR)/64bitonly/product/sdk_phone16k_x86_64.mk \
    $(LOCAL_DIR)/64bitonly/product/sdk_phone64_x86_64_minigbm.mk \
    $(LOCAL_DIR)/64bitonly/product/sdk_phone64_x86_64_riscv64.mk \
    $(LOCAL_DIR)/64bitonly/product/sdk_tablet_arm64.mk \
    $(LOCAL_DIR)/64bitonly/product/sdk_tablet_x86_64.mk \
    $(LOCAL_DIR)/64bitonly/product/sdk_phone64_arm64.mk \
    $(LOCAL_DIR)/64bitonly/product/sdk_phone64_arm64_minigbm.mk \
    $(LOCAL_DIR)/64bitonly/product/sdk_phone16k_arm64.mk \
    $(LOCAL_DIR)/64bitonly/product/sdk_phone64_arm64_riscv64.mk \
    $(LOCAL_DIR)/64bitonly/product/sdk_slim_x86_64.mk \
    $(LOCAL_DIR)/64bitonly/product/sdk_slim_arm64.mk \
```

**来源：** `device/generic/goldfish/AndroidProducts.mk`

### 2.6.10 `BoardConfig.mk`

`BoardConfig.mk` 文件定义设备的硬件级别配置。对于 goldfish ARM64 模拟器：

```makefile
# arm64 emulator specific definitions
TARGET_ARCH := arm64
TARGET_ARCH_VARIANT := armv8-a
TARGET_CPU_VARIANT := generic
TARGET_CPU_ABI := arm64-v8a

TARGET_2ND_ARCH_VARIANT := armv8-a
TARGET_2ND_CPU_VARIANT := generic

include device/generic/goldfish/board/BoardConfigCommon.mk

BOARD_BOOTIMAGE_PARTITION_SIZE := 0x02000000
BOARD_USERDATAIMAGE_PARTITION_SIZE := 576716800
```

**来源：** `device/generic/goldfish/board/emu64a/BoardConfig.mk`

所有 goldfish 变体共享的公共配置：

```makefile
include build/make/target/board/BoardConfigGsiCommon.mk

BOARD_VENDOR_SEPOLICY_DIRS += device/generic/goldfish/sepolicy/vendor
SYSTEM_EXT_PRIVATE_SEPOLICY_DIRS += \
  device/generic/goldfish/sepolicy/system_ext/private

TARGET_BOOTLOADER_BOARD_NAME := goldfish_$(TARGET_ARCH)

NUM_FRAMEBUFFER_SURFACE_BUFFERS := 3

# Build OpenGLES emulation guest and host libraries
BUILD_EMULATOR_OPENGL := true
BUILD_QEMU_IMAGES := true

# Build and enable the OpenGL ES View renderer
USE_OPENGL_RENDERER := true

# Emulator doesn't support sparse image format
TARGET_USERIMAGES_SPARSE_EXT_DISABLED := true

# emulator is Non-A/B device
AB_OTA_UPDATER := none
AB_OTA_PARTITIONS :=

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

BOARD_SYSTEMIMAGE_FILE_SYSTEM_TYPE := $(EMULATOR_RO_PARTITION_FS)
BOARD_PRODUCTIMAGE_FILE_SYSTEM_TYPE := $(EMULATOR_RO_PARTITION_FS)
BOARD_SYSTEM_EXTIMAGE_FILE_SYSTEM_TYPE := $(EMULATOR_RO_PARTITION_FS)

BOARD_USES_SYSTEM_DLKMIMAGE := true
BOARD_SYSTEM_DLKMIMAGE_FILE_SYSTEM_TYPE := erofs

#vendor boot
BOARD_INCLUDE_DTB_IN_BOOTIMG := false
BOARD_BOOT_HEADER_VERSION := 4
BOARD_MKBOOTIMG_ARGS += --header_version $(BOARD_BOOT_HEADER_VERSION)
BOARD_VENDOR_BOOTIMAGE_PARTITION_SIZE := 0x06000000
BOARD_RAMDISK_USE_LZ4 := true
```

**来源：** `device/generic/goldfish/board/BoardConfigCommon.mk`

关键的 `BOARD_*` 变量：

| Variable | Purpose |
|----------|---------|
| `TARGET_ARCH` | 主架构（arm64、x86_64 等） |
| `TARGET_ARCH_VARIANT` | 架构变体（armv8-a 等） |
| `TARGET_CPU_VARIANT` | CPU 变体（generic、cortex-a53 等） |
| `TARGET_CPU_ABI` | CPU ABI 字符串（arm64-v8a、x86_64 等） |
| `BOARD_BOOTIMAGE_PARTITION_SIZE` | Boot 分区大小 |
| `BOARD_SUPER_PARTITION_SIZE` | Super 分区大小 |
| `BOARD_SUPER_PARTITION_GROUPS` | 动态分区组 |
| `BOARD_SYSTEMIMAGE_FILE_SYSTEM_TYPE` | 系统映像文件系统类型（ext4、erofs） |
| `BOARD_BOOT_HEADER_VERSION` | 启动映像标头版本 |
| `BOARD_VENDOR_SEPOLICY_DIRS` | 供应商 SEPolicy 目录 |

### 2.6.11 产品配置流程（The Product Configuration Flow）

从 `lunch` 到已配置构建的完整流程：

```mermaid
graph TB
    L[lunch aosp_arm64] --> TP[TARGET_PRODUCT=aosp_arm64]
    TP --> AP["Find AndroidProducts.mk<br/>that lists aosp_arm64.mk"]
    AP --> PM[Load aosp_arm64.mk]
    PM --> IP1["inherit-product:<br/>core_64_bit.mk"]
    PM --> IP2["inherit-product:<br/>generic_system.mk"]
    PM --> IP3["inherit-product:<br/>aosp_product.mk"]
    PM --> IP4["inherit-product:<br/>device.mk"]

    IP1 --> ARCH["Set TARGET_ARCH=arm64<br/>and multilib config"]
    IP2 --> SYS["Set base system<br/>PRODUCT_PACKAGES"]
    IP3 --> PRD["Set product-specific<br/>packages"]
    IP4 --> DEV[Load device config]

    DEV --> BC["BoardConfig.mk<br/>TARGET_ARCH, partition sizes,<br/>filesystem types, SEPolicy"]

    ARCH --> BUILD[Build System Ready]
    SYS --> BUILD
    PRD --> BUILD
    BC --> BUILD

    style L fill:#4a90d9,color:#fff
    style BUILD fill:#50b848,color:#fff
    style BC fill:#e8a838,color:#fff
```

---
## 2.7 APEX：模块化系统组件

### 2.7.1 什么是 APEX？

APEX（Android Pony EXpress）是 Android 10 引入的一种容器格式，允许系统组件独立于完整操作系统进行更新。在 APEX 出现之前，更新系统库或运行时需要完整的 OTA（空中下载）更新。借助 APEX，单个组件（如 ART（Android Runtime）运行时、Wi‑Fi 协议栈或 DNS 解析器）可以通过 Google Play 商店或类似机制进行更新。

一个 APEX 文件是一种特殊的 Android 软件包，包含以下内容：

- 原生共享库（`.so` 文件）
- 可执行文件
- Java 库（JAR 文件）
- Android 应用（APK 文件）
- 配置文件
- 描述软件包的清单文件
- 用于验证启动集成的签名密钥

### 2.7.2 APEX 架构

```mermaid
graph TB
    subgraph "APEX File (.apex)"
        M[apex_manifest.json]
        AM[AndroidManifest.xml]
        PL[apex_payload.img]
        SIG[META-INF/ signatures]

        subgraph "apex_payload.img (ext4 or erofs)"
            LIB["lib/<br/>lib64/"]
            BIN[bin/]
            APP[app/]
            ETC[etc/]
            JARS[javalib/]
            FW[framework/]
        end

        PL --> LIB
        PL --> BIN
        PL --> APP
        PL --> ETC
        PL --> JARS
        PL --> FW
    end

    subgraph "On Device"
        STORE[/apex/com.android.wifi/]
        CURR[current/ -> v340000000]
        V1["v340000000/<br/>lib64/<br/>bin/<br/>app/<br/>etc/"]

        STORE --> CURR
        CURR --> V1
    end

    style M fill:#4a90d9,color:#fff
    style PL fill:#50b848,color:#fff
    style STORE fill:#e8a838,color:#fff
```

### 2.7.3 设备上 APEX 的生命周期

理解 APEX 在运行时的工作方式有助于解释构建时所需的约束：

```mermaid
graph TB
    subgraph "Boot Sequence"
        A[Device boots]
        B[init starts apexd]
        C["apexd scans /system/apex/<br/>and /data/apex/"]
        D["For each APEX:<br/>verify signature"]
        E["Mount apex_payload.img<br/>as loop device"]
        F["Bind-mount to<br/>/apex/{name}/current/"]
        G["Update linker<br/>configuration"]
        H["System uses libraries<br/>from /apex/{name}/"]

        A --> B --> C --> D --> E --> F --> G --> H
    end

    subgraph "Update Flow"
        U1["New APEX pushed<br/>to /data/apex/"]
        U2["apexd verifies<br/>new APEX"]
        U3["On next boot:<br/>new APEX activated"]
        U4["Old APEX retained<br/>for rollback"]

        U1 --> U2 --> U3 --> U4
    end

    style A fill:#4a90d9,color:#fff
    style E fill:#50b848,color:#fff
    style U1 fill:#e8a838,color:#fff
```

1. 启动时，`apexd`（APEX 守护进程）扫描 APEX 文件。
2. 使用预置的公钥验证每个 APEX 文件的签名。
3. 每个 APEX 内的 `apex_payload.img` 被挂载为循环设备（loop device）。
4. 挂载的文件系统被绑定挂载（bind mount）到 `/apex/<name>/current/`。
5. APEX 中的库和二进制文件通过链接器配置对系统可用。

预安装的 APEX 位于 `/system/apex/`。当收到更新（例如通过 Play 商店）时，新的 APEX 会被存储在 `/data/apex/` 中，并在下一次启动时激活。旧版本会保留以供回滚。

### 2.7.4 构建系统中的 APEX

APEX 构建逻辑位于 `build/soong/apex/`。主文件 `apex.go`（3096 行）定义了模块类型和构建逻辑：

```go
// package apex implements build rules for creating the APEX files which
// are container for lower-level system components.
// See https://source.android.com/devices/tech/ota/apex
package apex

func init() {
    registerApexBuildComponents(android.InitRegistrationContext)
}

func registerApexBuildComponents(ctx android.RegistrationContext) {
    ctx.RegisterModuleType("apex", BundleFactory)
    ctx.RegisterModuleType("apex_test", TestApexBundleFactory)
    ctx.RegisterModuleType("apex_vndk", vndkApexBundleFactory)
    ctx.RegisterModuleType("apex_defaults", DefaultsFactory)
    ctx.RegisterModuleType("prebuilt_apex", PrebuiltFactory)
    ctx.RegisterModuleType("override_apex", OverrideApexFactory)
    ctx.RegisterModuleType("apex_set", apexSetFactory)

    ctx.PreDepsMutators(RegisterPreDepsMutators)
    ctx.PostDepsMutators(RegisterPostDepsMutators)
}
```

```go
type apexBundle struct {
    android.ModuleBase
    android.DefaultableModuleBase

    properties apexBundleProperties

    // ...
}
```
**来源：** `build/soong/apex/apex.go`，第 45‑60 行

`apexBundleProperties` 结构体定义了 APEX 模块可声明的所有属性：

```go
type apexBundleProperties struct {
    // Json manifest file describing meta info of this APEX bundle.
    Manifest *string `android:"path"`

    // AndroidManifest.xml file used for the zip container
    AndroidManifest proptools.Configurable[string] `android:"path,..."`

    // Determines the file contexts file for setting security contexts
    File_contexts *string `android:"path"`

    // Canned fs config file for customizing file uid/gid/mod/capabilities
    Canned_fs_config proptools.Configurable[string] `android:"path,..."`

    ApexNativeDependencies

    Multilib apexMultilibProperties

    // List of runtime resource overlays (RROs)
    Rros []string

    // List of bootclasspath fragments
    Bootclasspath_fragments proptools.Configurable[[]string]

    // List of systemserverclasspath fragments
    Systemserverclasspath_fragments proptools.Configurable[[]string]

    // List of java libraries
    Java_libs []string

    // List of sh binaries
    Sh_binaries []string

    // List of platform_compat_config files
    Compat_configs []string

    // List of filesystem images
    Filesystems []string
    ...
}
```

```go
type apexBundleProperties struct {
    // Name of the APEX. If not set, it's derived from the module name.
    Apex_name *string

    // Minimum SDK version for this APEX.
    Min_sdk_version *string

    // Whether this APEX should be compressible.
    Compressible *bool

    // Whether this APEX is updatable.
    Updatable *bool

    // List of APEX names that this APEX requires.
    Installable *bool

    // ...
}
```
**来源：** `build/soong/apex/apex.go`，第 72‑120 行

完整的 `apexBundleProperties` 结构体还包含用于控制 APEX 更新行为的属性：

```go
// Whether this APEX is considered updatable or not. When set to true,
// this will enforce additional rules for making sure that the APEX is
// truly updatable. To be updatable, min_sdk_version should be set as
// well. This will also disable the size optimizations like symlinking
// to the system libs. Default is true.
Updatable *bool

// Whether this APEX can use platform APIs or not. Can be set to true
// only when `updatable: false`. Default is false.
Platform_apis *bool

// Whether this APEX is installable to one of the partitions like
// system, vendor, etc. Default: true.
Installable *bool

// The type of filesystem to use. Either 'ext4', 'f2fs' or 'erofs'.
// Default 'ext4'.
Payload_fs_type *string
```

```go
    // If set to true, the APEX will be available in the system image.
    Installable *bool

    // If set to true, the APEX is a flatten APEX.
    Flattened *bool

    // If set, the APEX supports seamless updates and provides a way to
    // call back into the system after the update is done.
    Supports_seamless_update *bool

    // ...
```
**来源：** `build/soong/apex/apex.go`，第 125‑147 行

`ApexNativeDependencies` 结构体定义了 APEX 内部包含什么：

```go
type ApexNativeDependencies struct {
    // List of native libraries embedded inside this APEX.
    Native_shared_libs proptools.Configurable[[]string]

    // List of JNI libraries embedded inside this APEX.
    Jni_libs proptools.Configurable[[]string]

    // List of rust dyn libraries embedded inside this APEX.
    Rust_dyn_libs []string

    // List of native executables embedded inside this APEX.
    Binaries proptools.Configurable[[]string]

    // List of native tests embedded inside this APEX.
    Tests []string

    // List of filesystem images embedded inside this APEX bundle.
    Filesystems []string

    // List of prebuilt_etcs embedded inside this APEX bundle.
    Prebuilts proptools.Configurable[[]string]
}
```

```go
type ApexNativeDependencies struct {
    // Native shared libraries to include in the APEX.
    Native_shared_libs proptools.Configurable[[]string]

    // Binaries to include in the APEX.
    Binaries proptools.Configurable[[]string]

    // Prebuilt shared libraries.
    Prebuilt_shared_libs proptools.Configurable[[]string]
}
```
**来源：** `build/soong/apex/apex.go`，第 188‑209 行

注意这里使用了 `proptools.Configurable[[]string]`——这是一种支持新版 select 语句条件机制的类型，使依赖列表可以根据构建配置发生变化。

### 2.7.5 声明一个 APEX 模块

下面以 Wi‑Fi 模块为例，展示声明 APEX 的完整模式：

```
// Step 1: Define the signing key
apex_key {
    name: "com.android.wifi.key",
    public_key: "com.android.wifi.avbpubkey",
    private_key: "com.android.wifi.pem",
}

// Step 2: Define the certificate
android_app_certificate {
    name: "com.android.wifi.certificate",
    certificate: "com.android.wifi",
}

// Step 3: Define defaults (optional, but recommended)
apex_defaults {
    name: "com.android.wifi-defaults",
    bootclasspath_fragments: ["com.android.wifi-bootclasspath-fragment"],
    systemserverclasspath_fragments: [
        "com.android.wifi-systemserverclasspath-fragment"
    ],
    key: "com.android.wifi.key",
    certificate: ":com.android.wifi.certificate",
    apps: ["OsuLogin", "ServiceWifiResources", "WifiDialog"],
    jni_libs: ["libservice-wifi-jni"],
    compressible: true,
}

// Step 4: Define the APEX itself
apex {
    name: "com.android.wifi",
    defaults: ["com.android.wifi-defaults"],
    manifest: "apex_manifest.json",
}
```

```json
apex {
    name: "com.android.wifi",
    defaults: ["com.android.wifi-defaults"],
    manifest: ":manifest",
    key: "com.android.wifi.key",
    updatable: true,
    min_sdk_version: "30",
    installable: true,
    compressible: false,
    native_shared_libs: [
        "libwifi-system-iface",
        "libwifi-hal",
    ],
    binaries: [
        "wificond",
    ],
    // ...
}
```
**来源：** `packages/modules/Wifi/apex/Android.bp`

### 2.7.6 模块如何声明 APEX 可用性

当某个库或二进制文件需要在 APEX 内可用时，会使用 `apex_available` 属性：

```
cc_library {
    name: "libwifi-jni",
    srcs: ["*.cpp"],
    shared_libs: ["liblog", "libbase"],

    // This library can be used in the wifi APEX and the platform
    apex_available: [
        "com.android.wifi",
        "//apex_available:platform",
    ],
}
```

```json
cc_library {
    name: "libfoo",
    apex_available: [
        "//apex_available:platform",
        "com.android.bar",
    ],
    // ...
}
```

特殊值 `//apex_available:platform` 表示该模块也可以在任何 APEX 之外使用（即直接在系统分区上使用）。如果没有这个值，模块仅限于在 APEX 内使用。

APEX 构建系统使用一种*变异器（mutator）* 为模块出现的每个 APEX 创建单独的构建变体。这确保了依赖关系在每个 APEX 中都能正确隔离。

### 2.7.7 AOSP 中的关键 APEX 模块

如 `base_system.mk` 所示，许多核心 Android 组件都是以 APEX 模块形式交付的：

| APEX 名称 | 组件 |
|-----------|-----------|
| `com.android.adbd` | Android 调试桥守护进程 |
| `com.android.art` | Android 运行时（ART） |
| `com.android.bt` | 蓝牙协议栈 |
| `com.android.conscrypt` | TLS/SSL 提供方 |
| `com.android.i18n` | 国际化（ICU） |
| `com.android.media` | 媒体框架 |
| `com.android.media.swcodec` | 软件编解码器 |
| `com.android.mediaprovider` | 媒体存储 |
| `com.android.os.statsd` | 统计守护进程 |
| `com.android.permission` | 权限控制器 |
| `com.android.resolv` | DNS 解析器 |
| `com.android.sdkext` | SDK 扩展 |
| `com.android.tethering` | 网络共享与连接 |
| `com.android.wifi` | Wi‑Fi 协议栈 |
| `com.android.neuralnetworks` | 神经网络 HAL |
| `com.android.virt` | 虚拟化框架 |

---
## 2.8 AOSP 中的 Bazel

### 2.8.1 为什么使用 Bazel？

Bazel 是 Google 的开源构建系统，由其内部系统 Blaze 演化而来。与 Soong 相比，它具备以下优势：

- **密封性（Hermeticity）：** 构建过程被沙盒化且可复现。
- **远程执行（Remote execution）：** 构建动作可以分发到集群执行。
- **缓存（Caching）：** 构建结果可以在开发者与 CI 之间共享。
- **可扩展性（Scalability）：** 面向数十亿行代码的代码仓库设计。
- **语言支持：** 通过 Starlark 规则对多种语言提供一流支持。

Google 一直在将 AOSP 的部分构建迁移至 Bazel，但这是一项渐进性的、持续数年的工作。

### 2.8.2 当前状态

截至当前 AOSP 发布版本，Bazel 在平台构建中的角色仍处于实验阶段且较为有限：

- **内核构建（Kleaf）：** 内核构建系统已迁移至 Bazel（见第 2.9 节）。
- **部分外部项目：** 一些外部项目（如 Skia）在保留 Soong 定义的同时，也维护着 Bazel 构建文件。
- **构建实验：** `build/pesto/experiments/` 目录中包含实验性的 Bazel 集成测试。

### 2.8.3 bp2build：已被移除的转换步骤

在几年时间里，该迁移依赖一个名为 `bp2build` 的工具，该工具位于 `build/soong/` 下，用于将 `Android.bp` 模块定义转换为 Bazel 的 `BUILD.bazel` 文件。它的工作原理是：解析所有 `Android.bp` 文件（与 Soong 解析方式相同），为每个已注册转换的模块类型生成对应的 Bazel 规则，并将 `BUILD.bazel` 文件写入 `Android.bp` 文件旁边。该转换是非强制且渐进的：只有显式开启该功能的模块才会被转换。

典型的转换会将如下 `Android.bp` 模块：

```
cc_library {
    name: "libfoo",
    srcs: ["foo.cpp"],
    shared_libs: ["libbar"],
}
```

转换为生成的 `BUILD.bazel` 规则，如下所示：

```python
cc_library_shared(
    name = "libfoo",
    srcs = ["foo.cpp"],
    dynamic_deps = [":libbar"],
)
```

`bp2build` 随后已从 AOSP 源码树中移除；`build/soong/bp2build/` 目录及相关功能代码均已不复存在。剩余的 Bazel 工作主要集中在 Kleaf（第 2.9 节）和 `build/pesto/` 实验上，而不是全树的 `Android.bp` 转换。

### 2.8.4 `build/pesto/` 目录

Bazel 集成实验位于 `build/pesto/` 目录中：

```
build/pesto/
  OWNERS
  experiments/
    prepare_bazel_test_env
```

该目录刻意保持精简——主要的 Bazel 工作在内核构建系统（Kleaf）以及那些自行维护 Bazel 构建文件的个体项目中。

### 2.8.5 使用 RBE 提升构建性能

AOSP 已通过 Soong 的 `remoteexec` 包（`build/soong/remoteexec/`）支持对部分构建动作使用 RBE（远程构建执行，Remote Build Execution）。要启用 RBE：

```bash
# Source the RBE setup script
source build/make/rbesetup.sh

# Set RBE-specific environment variables
export USE_RBE=1
export RBE_SERVICE=...  # Your RBE endpoint
export RBE_DIR=...      # RBE client directory

# Build with RBE
m -j200  # Higher parallelism since work is distributed
```

在正确配置 RBE 并拥有远程工作池后，构建时间可显著缩短：

| 构建类型 | 本地（16 核） | 启用 RBE（约 500 核） |
|-----------|------------------|----------------------|
| 全量清洁构建 | 3-4 小时 | 30-45 分钟 |
| 增量构建（小改动） | 5-15 分钟 | 2-5 分钟 |
| 增量构建（框架） | 20-40 分钟 | 10-15 分钟 |

性能提升源自：

- 在多台机器上分发编译任务
- 缓存编译结果（缓存命中 = 零开销）
- 降低 I/O 争用（远程机器使用高速存储）

### 2.8.6 Skia 的 Bazel 构建

其中一个较为成熟的 Bazel 集成案例是 Skia 图形库（`external/skia/bazel/`）。该目录包含一套完整的 Skia Bazel 构建系统，其中包含的文件如：

```
external/skia/bazel/
  BUILD.bazel              <-- Top-level build file
  Makefile                 <-- Compatibility wrapper
  buildrc                  <-- Bazel configuration
  cipd_deps.bzl            <-- CIPD dependency definitions
  common_config_settings/  <-- Shared configuration
  cpp_modules.bzl          <-- C++ module definitions
  deps.json                <-- Dependency metadata
  deps_parser/             <-- Dependency parser tool
  device_specific_configs/ <-- Per-device configurations
  external/                <-- External dependency rules
  flags.bzl                <-- Build flag definitions
  gcs_mirror.bzl           <-- Google Cloud Storage mirror rules
```

这展示了同时支持 Soong（用于集成到 AOSP 构建）和 Bazel（用于独立开发或远程执行）的项目的通用模式。

### 2.8.7 远程构建执行（RBE）

Bazel 的关键优势之一是对远程构建执行（RBE）的支持。AOSP 已通过 Soong 的 `remoteexec` 包（`build/soong/remoteexec/`）支持对部分构建动作使用 RBE。`build/make/rbesetup.sh` 脚本用于配置 RBE 凭据和终端。

RBE 的工作流程如下：

1. 分析构建图，找出可远程运行的动作
2. 将动作的输入上传至内容寻址存储（Content Addressable Store，CAS）
3. 在远程工作机上执行该动作
4. 下载输出（或从动作缓存中获取）

对于大型构建，RBE 通过将编译分发到数百台机器上，能够大幅缩短构建时间。

### 2.8.8 混合构建：已放弃的过渡方案

曾经，通向 Bazel 的计划路径是**混合构建**——Soong 和 Bazel 分别构建不同的模块，并整合输出到同一份 Ninja 清单中。`bp2build` 工具（第 2.8.3 节）生成 `BUILD.bazel` 文件，供 Bazel 这一半使用。该过渡方案已被放弃，`bp2build` 也已被移除；下面的图表记录了该计划原有形态。

```mermaid
graph LR
    subgraph "Current State"
        ABP[Android.bp] --> Soong[Soong]
        AMK[Android.mk] --> Kati[Kati]
        Soong --> NJ1[Ninja]
        Kati --> NJ1
    end

    subgraph "Mixed Build (former plan, since dropped)"
        ABP2[Android.bp] --> BP2B["bp2build (removed)"]
        BP2B --> BUILD[BUILD.bazel]
        BUILD --> Bazel[Bazel]
        ABP2 --> Soong2[Soong]
        Soong2 --> NJ2[Ninja]
        Bazel --> NJ2
    end

    subgraph "Goal as once stated"
        BUILD2[BUILD.bazel] --> Bazel2[Bazel]
        Bazel2 --> NJ3["Ninja / Direct"]
    end

    style Soong fill:#50b848,color:#fff
    style Bazel fill:#4a90d9,color:#fff
    style Bazel2 fill:#4a90d9,color:#fff
```

在该设计中，部分模块由 Soong 构建，另一些由 Bazel 构建，结果合并到单一 Ninja 清单。当前的构建完全由 Soong + Kati 驱动，全树的 `Android.bp` 到 Bazel 的转换已不复存在。
## 2.9 Kleaf——内核构建系统

### 2.9.1 概览

Kleaf（基于 Bazel 的内核构建系统）是 AOSP 的基于 Bazel 的内核构建系统。不同于平台构建（使用 Soong），内核构建已完全迁移至 Bazel。Kleaf 提供封闭、可复现的内核构建，支持以下特性：

- 多种架构（ARM64、ARM、x86_64、i386、RISC-V 64）
- 通用内核映像（Generic Kernel Image，GKI）架构
- 自定义和用户提供的工具链
- 远程构建执行
- 增量构建

### 2.9.2 工具链配置

Kleaf 的工具链配置位于 `prebuilts/clang/host/linux-x86/kleaf/`。关键文件包括：

**`architecture_constants.bzl`** 定义了支持的架构：

```python
"""List of supported architectures by Kleaf."""

ArchInfo = provider(
    "An architecture for a clang toolchain.",
    fields = {
        "name": "a substring of the name of the toolchain.",
        "target_os": "OS of the target platform",
        "target_cpu": "CPU of the target platform",
        "target_libc": "libc of the target platform",
    },
)

SUPPORTED_ARCHITECTURES = [
    ArchInfo(
        name = "1_linux_musl_x86_64",
        target_os = "linux",
        target_cpu = "x86_64",
        target_libc = "musl",
    ),
    ArchInfo(
        name = "2_linux_x86_64",
        target_os = "linux",
        target_cpu = "x86_64",
        target_libc = "glibc",
    ),
    ArchInfo(
        name = "android_arm64",
        target_os = "android",
        target_cpu = "arm64",
        target_libc = None,
    ),
    ArchInfo(
        name = "android_arm",
        target_os = "android",
        target_cpu = "arm",
        target_libc = None,
    ),
    ArchInfo(
        name = "android_x86_64",
        target_os = "android",
        target_cpu = "x86_64",
        target_libc = None,
    ),
    ArchInfo(
        name = "android_i386",
        target_os = "android",
        target_cpu = "i386",
        target_libc = None,
    ),
    ArchInfo(
        name = "android_riscv64",
        target_os = "android",
        target_cpu = "riscv64",
        target_libc = None,
    ),
]
```

**源文件：** `prebuilts/clang/host/linux-x86/kleaf/architecture_constants.bzl`

注意其中包含 `riscv64` —— 这反映了 AOSP 正在进行的对 RISC-V 架构的支持工作，预计这一架构对 Android 设备将变得越来越重要。

**`clang_toolchain.bzl`** 定义了实际的 Clang 工具链规则：

```python
"""Defines a cc toolchain for kernel build, based on clang."""

load("@kernel_toolchain_info//:dict.bzl", "VARS")
load("@rules_cc//cc/toolchains:cc_toolchain.bzl", "cc_toolchain")
load(":clang_config.bzl", "clang_config")

_CC_TOOLCHAIN_TYPE = Label("@bazel_tools//tools/cpp:toolchain_type")

def _clang_toolchain_internal(
        name,
        clang_version,
        arch,
        clang_pkg,
        clang_all_binaries,
        clang_includes,
        linker_files = None,
        sysroot_label = None,
        sysroot_dir = None,
        ...):
    """Defines a cc toolchain for kernel build, based on clang.

    Args:
        name: name of the toolchain
        clang_version: value of `CLANG_VERSION`, e.g. `r475365b`.
        arch: an ArchInfo object to look up extra kwargs.
        ...
    """
```

**源文件：** `prebuilts/clang/host/linux-x86/kleaf/clang_toolchain.bzl`，第 15-50 行

### 2.9.3 工具链解析

Kleaf 支持两种类型的工具链，如其 README 所述：

1. **默认工具链：** 命名为 `{target_os}_{target_cpu}_clang_toolchain`，当没有指定版本时，这些工具链会作为回退使用。

2. **用户工具链：** 通过 `--user_clang_toolchain` 标志提供，这些工具链会覆盖默认项，用于开发或测试。

解析过程遵循 Bazel 的标准工具链解析机制：

```
For a build without any flags or transitions, Bazel uses
"single-platform builds" by default, so the target platform is
the same as the execution platform with two constraint values:
(linux, x86_64).

In Kleaf, if a target is built with --config=android_{cpu}, or
is wrapped in an android_filegroup with a given cpu, the target
platform has two constraint values (android, {cpu}).
```

**源文件：** `prebuilts/clang/host/linux-x86/kleaf/README.md`，第 88-99 行

### 2.9.4 使用 Kleaf 构建内核

要使用 Kleaf 构建内核，你需要通过 Bazel 命令（通常由 `build/kernel/build.sh` 或 `tools/bazel` 脚本封装）进行操作：

```bash
# Build the GKI kernel for ARM64
tools/bazel run //common:kernel_aarch64_dist

# Build with a custom toolchain
tools/bazel run --user_clang_toolchain=/path/to/toolchain \
  //common:kernel_aarch64_dist

# Build kernel modules for a specific device
tools/bazel run //private/google-modules/soc/gs201:zuma_dist

# Build with debugging enabled
tools/bazel run //common:kernel_aarch64_debug_dist
```

Kleaf 构建系统定义了几个关键的 Bazel 规则：

| 规则                     | 用途                           |
|--------------------------|--------------------------------|
| `kernel_build`           | 构建内核二进制文件             |
| `kernel_modules`         | 构建内核模块（.ko 文件）       |
| `kernel_images`          | 构建启动镜像                   |
| `kernel_modules_install` | 将模块安装到暂存目录           |
| `kernel_uapi_headers`    | 生成用户空间 API 头文件        |
| `ddk_module`             | 构建设备驱动套件模块           |
| `android_filegroup`      | 使用 Android 平台注解对文件分组 |

#### Kleaf 构建配置

Kleaf 利用 Bazel 的配置系统来处理不同的构建变体：

```python
# Example from a kernel BUILD.bazel file
kernel_build(
    name = "kernel_aarch64",
    outs = [
        "Image",
        "Image.lz4",
        "System.map",
        "vmlinux",
        "vmlinux.symvers",
    ],
    build_config = "build.config.gki.aarch64",
    module_outs = [
        # GKI modules
        "drivers/block/virtio_blk.ko",
        "drivers/net/virtio_net.ko",
        "fs/erofs/erofs.ko",
        ...
    ],
)
```

`build_config` 文件用于指定内核配置选项（类似于传统的 `defconfig` 机制，但针对 Bazel 进行了适配）。

### 2.9.5 与 GKI 的关系

**通用内核映像（Generic Kernel Image，GKI）** 是 Android 在不同设备间标准化内核的方法。Kleaf 就是用来生成 GKI 内核的构建系统。

```mermaid
graph TB
    subgraph "GKI Architecture"
        GKI["Generic Kernel Image<br/>common kernel binary"]
        VK["Vendor Kernel Modules<br/>device-specific .ko files"]
        DT["Device Tree / DTBO<br/>hardware description"]

        GKI --> BOOT[boot.img]
        VK --> VBOOT[vendor_boot.img]
        DT --> DTBO[dtbo.img]
    end

    subgraph "Kleaf Build"
        KB[kernel_build rule]
        KM[kernel_modules rule]
        KI[kernel_images rule]

        KB --> GKI
        KM --> VK
        KI --> BOOT
        KI --> VBOOT
    end

    subgraph "Toolchain"
        CLANG[Clang/LLVM toolchain]
        KLEAF[Kleaf toolchain rules]

        KLEAF --> CLANG
        CLANG --> KB
    end

    style GKI fill:#4a90d9,color:#fff
    style KB fill:#50b848,color:#fff
    style CLANG fill:#e8a838,color:#fff
```

GKI 将内核拆分为：

- 一个**通用内核二进制文件**（由 Android 通用内核源代码构建），该文件在所有使用相同 Android 版本的设备上保持一致
- **供应商内核模块**（`.ko` 文件），其中包含设备特定的驱动程序

Kleaf 同时构建这两个组件，通用内核是主要的 GKI 产出，而供应商模块则针对每台设备单独构建。

### 2.9.6 GKI 合规性与稳定性

GKI 架构对内核模块施加了严格的要求：

- **KMI（内核模块接口）稳定性：** 通用内核与供应商模块之间的接口必须在一个 GKI 版本内保持稳定。针对 GKI 6.1 编译的供应商模块必须能与任何 GKI 6.1 内核一起工作。
- **符号列表：** GKI 内核导出一组已定义的、可供供应商模块使用的符号。符号列表受版本控制。
- **模块签名：** 所有 GKI 模块都必须使用 GKI 签名密钥进行签名。
- **ABI 监控：** 自动化工具会对比构建之间的内核 ABI，以检测破坏性变更。

Kleaf 将这些要求集成到其构建规则中，自动检查 KMI 合规性并生成已签名的模块。

### 2.9.7 Kleaf 与传统内核构建的对比

对比传统内核构建与 Kleaf：

| 方面               | 传统（`build/build.sh`） | Kleaf（Bazel）           |
|---------------------|---------------------------|----------------------------|
| 构建工具            | Shell 脚本 + Make         | Bazel                      |
| 封闭性              | 依赖宿主机工具            | 完全封闭                   |
| 缓存                | 无（或手工）              | 内置内容寻址缓存           |
| 远程执行            | 否                        | 是（通过 RBE）             |
| 增量构建            | 有限                      | 完全的 Bazel 增量构建      |
| 工具链管理          | 手工管理                  | Bazel 工具链规则           |
| 可复现性            | 尽力而为                  | 有保证                     |
| 配置                | build.config 文件         | Bazel 配置 + build.config  |
| 多设备支持          | 顺序构建                  | 并行构建                   |

向 Kleaf 的迁移是 AOSP 中最成功的 Bazel 集成案例之一，展现了 Bazel 封闭构建模型带来的好处。

### 2.9.8 关键的 Kleaf 文件

| 文件                                    | 用途                                |
|-----------------------------------------|-------------------------------------|
| `BUILD.bazel`                           | 顶层工具链声明                      |
| `clang_toolchain.bzl`                   | Clang 工具链规则定义                |
| `architecture_constants.bzl`            | 支持的架构定义                      |
| `clang_config.bzl`                      | Clang 配置（标志、特性）            |
| `clang_toolchain_repository.bzl`        | 用户工具链的仓库规则                |
| `common.bzl`                            | 通用工具                            |
| `linux.bzl`                             | 特定于 Linux 的配置                 |
| `android.bzl`                           | 特定于 Android 的配置               |
| `empty_toolchain.bzl`                   | 用于不支持的平台的无操作（no-op）工具链 |
| `template_BUILD.bazel`                  | 用于生成 BUILD 文件的模板           |

---
## 2.10 高级主题

### 2.10.1 `soong.<TARGET_PRODUCT>.variables` 桥接文件

Soong 和 Kati 需要共享配置信息。Kati 会写入一个 JSON 文件，供 Soong 读取。该文件的路径由 `TARGET_PRODUCT`（即你的 lunch 组合中的产品部分——例如对于
`lunch aosp_cf_x86_64_phone-trunk_staging-userdebug`，
`TARGET_PRODUCT=aosp_cf_x86_64_phone`）决定：

```
out/soong/soong.<TARGET_PRODUCT>.variables
```

该路径在 `build/make/core/config.mk:1317` 中构建：

```makefile
SOONG_VARIABLES := $(SOONG_OUT_DIR)/soong.$(TARGET_PRODUCT)$(COVERAGE_SUFFIX).variables
```

对于上面提到的 `aosp_cf_x86_64_phone` lunch 组合，该文件为
`out/soong/soong.aosp_cf_x86_64_phone.variables`。一个典型的内容示例如下：

```json
{
    "Platform_sdk_version": 37,
    "Platform_sdk_codename": "Baklava",
    "Platform_version_active_codenames": ["Baklava"],
    "DeviceName": "generic_arm64",
    "DeviceArch": "arm64",
    "DeviceArchVariant": "armv8-a",
    "DeviceCpuVariant": "generic",
    "DeviceSecondaryArch": "",
    "Aml_abis": ["arm64-v8a"],
    "Eng": true,
    "Debuggable": true,
    ...
}
```

该文件桥接了 Make 世界（产品配置所在之处）与 Go 世界（模块编译发生之处）。当你在 `.mk` 文件中更改产品变量时，这些更改会通过此文件流向 Soong，影响其行为。（只有当 `TARGET_PRODUCT` 未设置时，Soong 才会回退到普通的 `out/soong/soong.variables`；已执行 lunch 的构建始终会写入带产品后缀的文件。）

### 2.10.2 ABI 稳定性与 VNDK

Android 构建系统通过多种机制强制保证 **ABI（Application Binary Interface，应用二进制接口）稳定性**：

- **VNDK（Vendor Native Development Kit，供应商原生开发套件）：** 一组系统库，供应商可依赖它们，并保证跨 Android 版本拥有稳定的 ABI。
- **AIDL 接口：** 系统分区与供应商分区之间稳定的 IPC 接口。
- **HIDL 接口：** 硬件抽象层接口（旧版，正逐步被 AIDL 取代）。
- **System SDK：** 为供应商应用提供的稳定 Java API。

构建系统会追踪哪些模块属于 VNDK，并强制执行依赖规则：

```
// Module that is part of the VNDK
cc_library {
    name: "libcutils",
    vndk: {
        enabled: true,
    },
    ...
}
```

供应商模块只能依赖 VNDK 库及其自己的私有库。构建系统会拒绝那些通过非稳定接口跨越系统/供应商边界的依赖。

### 2.10.3 构建标志与功能开关

AOSP 使用 **aconfig**（Android Configuration）来管理功能标志：

```
// Flag declaration (in .aconfig file)
package: "com.android.settings.flags"

flag {
    name: "new_wifi_page"
    namespace: "settings_ui"
    description: "Enable the redesigned WiFi settings page"
    bug: "b/123456789"
}
```

功能标志在构建时根据发布配置解析：

```
// Using a flag in Android.bp
cc_library {
    name: "libwifi_settings",
    srcs: select(release_flag("RELEASE_NEW_WIFI_PAGE"), {
        true: ["new_wifi_page.cpp"],
        default: ["old_wifi_page.cpp"],
    }),
}
```

这一机制使得同一源代码树可以根据不同的发布配置产出不同的构建，而无需维护单独的分支。

### 2.10.4 构建系统指标

AOSP 构建系统会收集关于构建性能的详细指标：

```bash
# Build with metrics collection
m --build-event-log=build_event.log

# View build metrics
cat out/soong_build_metrics.pb | protoc --decode=...
```

关键指标包括：

- 总构建时间
- 每个阶段所花费的时间（Soong、Kati、Ninja）
- 处理的模块数量
- 缓存命中率
- 内存使用峰值
- I/O 统计信息

这些指标对于识别构建性能瓶颈和追踪各版本间的改进至关重要。

### 2.10.5 可重现构建

AOSP 致力于实现可重现构建——即给定相同的源代码和构建环境，输出应当完全一致。这通过以下方式实现：

- **固定时间戳：** 构建输出使用确定性的时间戳，而非当前时间。
- **有序的输入：** 文件列表和目录遍历经过排序，以消除因顺序引起的差异。
- **封闭式工具链：** 预构建的编译器和工具已签入代码仓库。
- **沙盒化构建：** Soong 限制对声明输入之外文件的访问。
- **BUILD_DATETIME_FILE：** 一个固定的构建时间戳，用于所有构建规则。

可重现性对于以下方面非常重要：

- 安全审计（验证二进制文件与其源代码是否匹配）
- CI/CD 缓存（相同的输入产生相同的输出）
- 法规遵从（某些市场要求可重现构建）

### 2.10.6 构建系统内部机制：模块变体架构

构建系统最复杂的方面之一是模块变体管理。一个单独的 `cc_library` 声明可以展开为许多变体：

```mermaid
graph TB
    LIB[cc_library: libfoo]

    subgraph "Architecture Variants"
        ARM64[android_arm64]
        X86[android_x86_64]
        HOST[linux_glibc_x86_64]
    end

    subgraph "Link Type Variants"
        SHARED[shared]
        STATIC[static]
    end

    subgraph "APEX Variants"
        PLATFORM[platform]
        WIFI_APEX[com.android.wifi]
        MEDIA_APEX[com.android.media]
    end

    subgraph "Sanitizer Variants"
        NORMAL[normal]
        ASAN[asan]
        HWASAN[hwasan]
    end

    LIB --> ARM64
    LIB --> X86
    LIB --> HOST

    ARM64 --> SHARED
    ARM64 --> STATIC

    SHARED --> PLATFORM
    SHARED --> WIFI_APEX
    SHARED --> MEDIA_APEX

    PLATFORM --> NORMAL
    PLATFORM --> ASAN
    PLATFORM --> HWASAN

    style LIB fill:#4a90d9,color:#fff
    style ARM64 fill:#50b848,color:#fff
    style SHARED fill:#e8a838,color:#fff
    style PLATFORM fill:#d94a4a,color:#fff
```

因此，一个 `cc_library` 可以展开为数十个变体，每个变体都生成自己的二进制文件。变体系统通过以下方式系统地处理这种展开：

1. **架构变体处理器：** 为每个目标架构（arm64、x86_64 等）创建一个变体，外加宿主变体。
2. **链接类型变体处理器：** 创建共享库和静态库变体。
3. **APEX 变体处理器：** 为该库所在的每个 APEX 创建一个变体，外加一个平台变体。
4. **清理器变体处理器：** 为 ASan、TSan、HWSan 等创建变体。
5. **镜像变体处理器：** 为不同的分区镜像创建变体。

这就是 `out/soong/.intermediates/` 目录如此庞大的原因——它包含了每个模块、每个变体的独立构建产物。

### 2.10.7 Soong API 合规性数据库

Android 17 增加了一个构建全局的 **Soong API 数据库**，它捕获了构建分析过的每个模块的结构化快照——包括模块类型、位置、安装文件和已构建文件、许可证元数据、团队归属以及语言特定的依赖列表。这用于合规性和软件物料清单（SBOM）工具，而非编译本身。相关逻辑位于 `build/soong/soong_api/`，注册为一个并行的 Soong 单例：

```go
func init() {
    android.RegisterParallelSingletonType("soong_api_db", soongApiSingletonFactory)
}
```

**来源：** `build/soong/soong_api/soong_api.go`，第 35-37 行

该单例会遍历图中的每个模块代理，并为每个模块输出一个 `SoongApiModuleRecord`。该记录承载了模块标识、位置信息、目标/变体信息、状态以及针对每种语言的产物：

```go
func (c *soongApiSingleton) GenerateBuildActions(ctx android.SingletonContext) {
    var records []SoongApiModuleRecord

    ctx.VisitAllModuleProxies(func(m android.ModuleProxy) {
        commonInfo, ok := android.OtherModuleProvider(ctx, m,
            android.CommonModuleInfoProvider)
        if !ok {
            return
        }

        record := SoongApiModuleRecord{
            Name:          ctx.ModuleName(m),
            Type:          ctx.ModuleType(m),
            Path:          ctx.ModuleDir(m),
            Variant:       ctx.ModuleSubDir(m),
            IsPrimaryArch: ctx.IsPrimaryModule(m),
        }
        // ... fill license, team, test, and language metadata ...
        records = append(records, record)
    })

    // Export collected data to JSON, ZIP and DB
    c.exportRecords(ctx, records)
}
```

**来源：** `build/soong/soong_api/soong_api.go`，第 104-141 行

这些记录会写入 `soong_api.json`，打包到 `soong_api.zip` 中，并由 `soong_api_db_loader` 主机工具加载到可查询的 `soong_api.db` 中。每个记录还会记录 CIPD 溯源信息（`CipdVersion`、`CipdPackageName`），这就是源于 `cipd_package` 模块（第 2.4.2 节）的预构建组件，在生成 SBOM 时携带其上游包版本的方式。

### 2.10.8 部分分析（Partial Analysis）与按需变体（On-Demand Variants）

Soong 的分析阶段通常会在生成任何构建规则之前，实例化树中*每个*模块的*所有*变体，这也是为何一次干净的 `m nothing` 构建仍需要可观时间的原因之一。Android 17 引入了两种相关机制来缩小这部分工作量。

**部分分析**允许你将分析图限制在一组命名目标及其传递闭包中。`soong_ui` 读取 `SOONG_PARTIAL_ANALYSIS` 环境变量，并将其作为 `--partial-analysis-targets` 转发给 `soong_build`：

```go
if value, ok := ret.environ.Get("SOONG_PARTIAL_ANALYSIS"); ok {
    ret.partialAnalysisTargets = value
}
```

**来源：** `build/soong/ui/build/config.go`，第 367-369 行

之后，Blueprint 会安排变体处理器的顺序，使得“预部分分析”分组在部分分析切换点之前运行，之后仅将请求的目标纳入图中（`build/blueprint/context.go` 通过 `mutatorIndexPartialAnalysis` 和 `partialAnalysisTargets` 追踪此过程）。

**按需变体**则改变了变体的*具体化方式*。不是让每个变体处理器急于将每个模块拆分为所有可能的变体，而是模块组可以注册它*支持*的变体，然后仅在依赖边确实请求某个变体时才会懒创建。Blueprint 为每个模块组记录已被支持但尚未创建的变体：

```go
// Additional variations supported by this module group that were not
// created by Split.
supportedVariantsOnDemand map[string]TransitionInfos

// Map of requested variation map to on-demand variants.
// Set to empty at the end of mutator.
cachedVariantsOnDemand map[string]*moduleInfo
```

**来源：** `build/blueprint/context.go`，第 407-413 行

当某个依赖请求一个尚未急切拆分的变体时，Blueprint 会尝试按需创建它，重新运行相关的转换并缓存结果，以便重复请求代价很低。但在 Soong 无法预先知道消费者需要哪个变体的情况下——特别是组合的 Soong+Make（Kati）构建以及启用 `AllowMissingDependencies` 的构建——仍会通过 `SetSplitAllVariants(true)` 强制进行全量拆分：

```go
if configuration.Getenv("SOONG_SPLIT_ALL_VARIANTS") == "true" ||
    configuration.Getenv("RUN_BUILD_TESTS") == "true" ||
    cmdlineArgs.KatiEnabled ||
    configuration.AllowMissingDependencies() {
    ctx.SetSplitAllVariants(true)
}
```

**来源：** `build/soong/cmd/soong_build/main.go`，第 363-372 行

部分分析（图中模块更少）与按需变体（每个模块的变体更少）相结合，降低了聚焦构建的分析成本，这对开发人员全天进行的增量、单模块工作流程影响最大。
## 2.11 构建系统参考表

本节提供整合的参考表，以便在开发过程中快速查阅。

### 2.11.1 常用构建命令完整列表

| 命令 | 用途 | 示例 |
|---------|---------|---------|
| `source build/envsetup.sh` | 初始化构建环境 | 每个终端会话运行一次 |
| `lunch <target>` | 选择构建目标 | `lunch aosp_arm64` |
| `m` | 从源代码树根目录构建 | `m` 或 `m droid` |
| `m <module>` | 构建特定模块 | `m Settings` |
| `m <image>` | 构建特定映像 | `m systemimage` |
| `mm` | 构建当前目录 | `cd frameworks/base && mm` |
| `mmm <dir>` | 构建指定目录 | `mmm packages/apps/Settings` |
| `m clean` | 删除输出目录 | |
| `m nothing` | 仅运行设置过程 | 可用于检查配置 |
| `m soong_docs` | 生成模块文档 | 输出在 out/soong/docs/ |
| `m json-module-graph` | 生成模块图 | |
| `m module-info` | 生成模块索引 | |
| `atest <test>` | 运行测试 | `atest SettingsTests` |
| `croot` | 切换到源代码树根目录 | |
| `gomod <module>` | 切换到模块的源目录 | `gomod Settings` |
| `pathmod <module>` | 打印模块的路径 | `pathmod Settings` |
| `outmod <module>` | 打印模块的输出路径 | `outmod Settings` |
| `allmod` | 列出所有模块 | |
| `refreshmod` | 刷新模块索引 | |
| `printconfig` | 显示构建配置 | |
| `get_build_var <var>` | 打印某个构建变量的值 | `get_build_var TARGET_PRODUCT` |
| `showcommands <target>` | 显示构建命令 | |
| `bpfmt -w .` | 格式化 Android.bp 文件 | |
| `androidmk Android.mk` | 将 mk 文件转换为 bp 文件 | |
| `tapas <app>` | 构建非捆绑应用 | `tapas Camera eng` |
| `banchan <apex>` | 构建非捆绑 APEX | `banchan com.android.wifi arm64` |

### 2.11.2 关键环境变量

| 变量 | 设置来源 | 用途 |
|----------|--------|---------|
| `TOP` | envsetup.sh | 源代码树的根目录 |
| `TARGET_PRODUCT` | lunch | 产品名称（例如 `aosp_arm64`） |
| `TARGET_BUILD_VARIANT` | lunch | 构建变体（`eng`/`userdebug`/`user`） |
| `TARGET_RELEASE` | lunch | 发布配置 |
| `TARGET_BUILD_TYPE` | lunch | 始终为 `release` |
| `TARGET_BUILD_APPS` | tapas/banchan | 非捆绑应用/APEX 名称 |
| `ANDROID_PRODUCT_OUT` | lunch | 设备输出目录的路径 |
| `ANDROID_HOST_OUT` | lunch | 主机工具输出路径 |
| `ANDROID_BUILD_TOP` | envsetup.sh | 与 TOP 相同（已弃用） |
| `ANDROID_JAVA_HOME` | lunch | JDK 路径 |
| `OUT_DIR` | 用户（可选） | 覆盖输出目录（默认：`out`） |
| `USE_CCACHE` | 用户（可选） | 启用 ccache（设为 `1` 启用） |
| `CCACHE_DIR` | 用户（可选） | ccache 目录位置 |
| `SOONG_DELVE` | 用户（可选） | soong_build 的调试端口 |
| `SOONG_UI_DELVE` | 用户（可选） | soong_ui 的调试端口 |
| `NINJA_STATUS` | 用户（可选） | 自定义 Ninja 状态格式 |

### 2.11.3 cc_library 常见的 Android.bp 属性

| 属性 | 类型 | 用途 |
|----------|------|---------|
| `name` | 字符串 | 模块名称（必须唯一） |
| `srcs` | 字符串列表 | 源文件（支持通配符） |
| `exclude_srcs` | 字符串列表 | 要从 srcs 中排除的文件 |
| `generated_sources` | 字符串列表 | 生成源代码的模块 |
| `generated_headers` | 字符串列表 | 生成头文件的模块 |
| `cflags` | 字符串列表 | C/C++ 编译器标志 |
| `cppflags` | 字符串列表 | 仅 C++ 编译器标志 |
| `conlyflags` | 字符串列表 | 仅 C 编译器标志 |
| `asflags` | 字符串列表 | 汇编标志 |
| `ldflags` | 字符串列表 | 链接器标志 |
| `shared_libs` | 字符串列表 | 共享库依赖 |
| `static_libs` | 字符串列表 | 静态库依赖 |
| `whole_static_libs` | 字符串列表 | 要完全包含的静态库 |
| `header_libs` | 字符串列表 | 仅头文件依赖 |
| `runtime_libs` | 字符串列表 | 仅运行时共享库 |
| `local_include_dirs` | 字符串列表 | 私有包含路径 |
| `export_include_dirs` | 字符串列表 | 公共包含路径 |
| `export_shared_lib_headers` | 字符串列表 | 传递导出头文件 |
| `stl` | 字符串 | C++ STL 选择 |
| `host_supported` | 布尔值 | 是否也为宿主机构建 |
| `device_supported` | 布尔值 | 是否为设备构建（默认：true） |
| `vendor` | 布尔值 | 是否安装到 vendor 分区 |
| `vendor_available` | 布尔值 | 是否可供 vendor 模块使用 |
| `recovery_available` | 布尔值 | 是否在 recovery 模式下可用 |
| `apex_available` | 字符串列表 | 此模块可位于其中的 APEX 模块 |
| `min_sdk_version` | 字符串 | 最低 SDK 版本 |
| `defaults` | 字符串列表 | 要从中继承属性的默认模块 |
| `visibility` | 字符串列表 | 可见性规则 |
| `enabled` | 布尔值 | 模块是否启用 |
| `arch` | 映射 | 架构特定属性 |
| `target` | 映射 | 目标特定属性（android/host） |
| `multilib` | 映射 | 多库属性（lib32/lib64） |
| `sanitize` | 映射 | 消毒器配置 |
| `strip` | 映射 | 符号剥离配置 |
| `pack_relocations` | 布尔值 | 是否打包重定位信息（默认：true） |
| `allow_undefined_symbols` | 布尔值 | 是否允许未定义符号 |
| `nocrt` | 布尔值 | 不链接 C 运行时启动代码 |
| `no_libcrt` | 布尔值 | 不链接编译器运行时库 |
| `stubs` | 映射 | 为版本控制生成存根（stubs） |
| `vndk` | 映射 | VNDK 配置 |

### 2.11.4 android_app 常见的 Android.bp 属性

| 属性 | 类型 | 用途 |
|----------|------|---------|
| `name` | 字符串 | 模块名称 |
| `srcs` | 字符串列表 | Java/Kotlin 源文件 |
| `resource_dirs` | 字符串列表 | Android 资源目录 |
| `asset_dirs` | 字符串列表 | 资产目录 |
| `manifest` | 字符串 | AndroidManifest.xml 路径 |
| `static_libs` | 字符串列表 | 静态 Java 库依赖 |
| `libs` | 字符串列表 | 仅编译时依赖 |
| `platform_apis` | 布尔值 | 是否使用平台（隐藏）API |
| `certificate` | 字符串 | 签名证书 |
| `privileged` | 布尔值 | 是否作为特权应用安装 |
| `overrides` | 字符串列表 | 此应用替换的应用 |
| `required` | 字符串列表 | 也必须一并安装的模块 |
| `dex_preopt` | 映射 | DEX 预优化设置 |
| `optimize` | 映射 | ProGuard/R8 优化配置 |
| `aaptflags` | 字符串列表 | 额外的 AAPT 标志 |
| `package_name` | 字符串 | 覆盖默认的包名 |
| `sdk_version` | 字符串 | 构建所基于的 SDK 版本 |
| `min_sdk_version` | 字符串 | 最低 SDK 版本 |
| `target_sdk_version` | 字符串 | 目标 SDK 版本 |
| `uses_libs` | 字符串列表 | 共享库依赖 |
| `optional_uses_libs` | 字符串列表 | 可选的共享库依赖 |
| `jni_libs` | 字符串列表 | JNI 原生库 |
| `use_resource_processor` | 布尔值 | 是否启用资源处理器 |
| `javac_shard_size` | 整数 | 每个 javac 分片的文件数 |
| `errorprone` | 映射 | Error-prone 检查器配置 |

### 2.11.5 目录结构速查

| 路径 | 内容 |
|------|----------|
| `art/` | Android 运行时（ART 虚拟机、dex2oat 等） |
| `bionic/` | C 库（libc、libm、libdl、链接器） |
| `bootable/` | Recovery、引导加载程序库 |
| `build/blueprint/` | Blueprint 元构建框架 |
| `build/make/` | 基于 Make 的构建系统及产品配置 |
| `build/soong/` | Soong 构建系统（Go 语言实现） |
| `build/pesto/` | Bazel 集成实验 |
| `build/release/` | 发布配置（发布配置、标志声明/值） |
| `build/soong/soong_api/` | Soong API 合规数据库单例（Android 17） |
| `build/soong/siso_config/` | 用于 RBE/缓存的 Siso Starlark 配置（Android 17） |
| `cts/` | 兼容性测试套件（Compatibility Test Suite） |
| `prebuilts/siso/` | 预构建的 Siso 构建执行器二进制文件（Android 17 默认） |
| `dalvik/` | Dalvik 虚拟机（历史性） |
| `development/` | 开发者工具和示例 |
| `device/` | 设备配置 |
| `device/generic/goldfish/` | 模拟器（Goldfish）设备 |
| `device/google/cuttlefish/` | 虚拟设备（Cuttlefish） |
| `external/` | 第三方项目（700 多个仓库） |
| `frameworks/base/` | 核心 Android 框架 |
| `frameworks/native/` | 原生框架（SurfaceFlinger、Binder） |
| `frameworks/av/` | 音频/视频框架 |
| `hardware/interfaces/` | HIDL/AIDL HAL 定义 |
| `kernel/` | 内核构建配置和预构建件 |
| `libcore/` | 核心 Java 库（基于 OpenJDK） |
| `packages/apps/` | 系统应用 |
| `packages/modules/` | Mainline 模块（APEX） |
| `packages/providers/` | 内容提供者 |
| `packages/services/` | 系统服务 |
| `prebuilts/` | 预构建工具（Clang、JDK、SDK 等） |
| `system/core/` | 核心系统实用程序（init、adb、logcat） |
| `system/extras/` | 额外的系统实用程序 |
| `system/sepolicy/` | SELinux 策略 |
| `tools/` | 开发工具 |
| `vendor/` | 供应商特定代码 |

---
## 2.12 构建系统术语词汇表

| 术语 | 定义 |
|------|-----------|
| **ABI** | 应用二进制接口（Application Binary Interface）。两个程序模块之间的二进制级接口，定义数据类型、大小、对齐、调用约定和系统调用号。 |
| **AIDL** | Android 接口定义语言（Android Interface Definition Language）。用于定义系统组件之间稳定的 IPC 接口。 |
| **Android.bp** | Soong 使用的蓝图文件格式。一种声明式、类 JSON 语法，用于定义构建模块。 |
| **Android.mk** | 基于 Make 的旧式模块定义格式。仍受支持，但正逐渐被 Android.bp 取代。 |
| **APEX** | Android Pony Express（APEX）。一种用于可独立更新的系统组件的容器格式。 |
| **Blueprint** | 蓝图（Blueprint）。Soong 底层的元构建框架。一个用于解析模块定义并生成 Ninja 清单的 Go 库。 |
| **BoardConfig.mk** | 设备级配置文件，定义架构、分区大小和硬件特性。 |
| **bp2build** | 一个已被移除的工具，在早前的 Soong 至 Bazel 迁移过程中，曾将 Android.bp 文件转换为 Bazel BUILD 文件。 |
| **bpfmt** | 蓝图文件格式化工具（类似 Go 的 gofmt）。 |
| **Context** | 蓝图中的中央状态对象，负责协调四个构建阶段。 |
| **Cuttlefish** | 一种云友好的 Android 虚拟设备（是 Goldfish 模拟器的替代方案）。 |
| **Dynamic Partitions** | 一种逻辑卷系统，允许在单个 `super.img` 内灵活调整分区大小。 |
| **GKI** | 通用内核镜像（Generic Kernel Image）。在相同 Android 版本的不同设备间共享的标准化内核二进制文件。 |
| **Goldfish** | 基于 QEMU 的传统 Android 模拟器设备。 |
| **GSI** | 通用系统镜像（Generic System Image）。一个应能在任何符合 Project Treble 要求的设备上工作的 system.img。 |
| **HIDL** | 硬件接口定义语言（Hardware Interface Definition Language）。传统的 HAL 接口语言，正被 AIDL 取代。 |
| **Kati** | 一个用 Go 编写的兼容 Make 的构建工具，AOSP 用它代替 GNU Make。 |
| **Kleaf** | 基于 Bazel 的内核构建系统。其名称由 "kernel" 和 "leaf"（Bazel）组合而成。 |
| **KMI** | 内核模块接口（Kernel Module Interface）。GKI 内核与供应商内核模块之间的稳定 ABI。 |
| **Mainline** | 一项 Android 项目，旨在通过 Play 商店利用 APEX 和 APK 交付操作系统组件更新。 |
| **Manifest** | 一份 XML 文件，定义了构成 AOSP 源码树的 Git 仓库集合。 |
| **Module** | 模块（Module）。Soong 中的基本构建单元。类似于 Make 或 Bazel 中的“目标（target）”。 |
| **Mutator** | 变体器（Mutator）。一个蓝图函数，通过访问模块来修改它们（例如创建架构变体）。 |
| **Ninja** | 一个快速、低级的构建执行工具。Soong 和 Kati 生成 Ninja 清单；Ninja 负责执行这些清单。 |
| **PDK** | 平台开发工具包（Platform Development Kit）。AOSP 的一个子集，供硬件合作伙伴用于早期设备适配。 |
| **Provider** | 提供者（Provider）。蓝图在依赖图中模块间传递结构化数据的机制。 |
| **RBE** | 远程构建执行（Remote Build Execution）。将构建操作分发到集群中，以加快构建速度。 |
| **repo** | 一个 Python 工具，通过清单文件管理多个 Git 仓库。 |
| **Siso** | 一个兼容 Ninja 的构建执行器，原生支持远程执行和缓存。是 Android 17 中的默认执行器（可通过 `SOONG_NINJA` 选择）。 |
| **Soong** | Android 的主要构建系统，构建于蓝图之上。处理 Android.bp 文件。 |
| **soong_ui** | 构建系统驱动/入口点。协调 Soong、Kati 以及构建执行器（Siso 或 Ninja）。 |
| **super.img** | 动态分区的容器镜像。包含 system、vendor、product 等分区。 |
| **Treble** | 将操作系统框架与供应商特定代码分离的 Android 架构，能加快更新速度。 |
| **Variant** | 变体（Variant）。同一模块的多个构建版本之一（例如 arm64 共享、arm64 静态、x86_64 共享等）。 |
| **VNDK** | 供应商原生开发工具包（Vendor Native Development Kit）。一组对供应商保证 ABI 稳定性的系统库。 |
## 2.13 延伸阅读

### 树内文档

以下文件位于你的 AOSP 检出版本中，提供了权威参考信息：

- **`build/soong/README.md`** -- 详尽的 Soong 与 Android.bp 参考（737 行）。涵盖模块语法、变量、条件语句、命名空间、可见性和调试。
- **`build/blueprint/doc.go`** -- Blueprint 框架架构概览。解释了元构建概念、四个构建阶段以及修改器系统。
- **`build/make/Changes.md`** -- 构建系统变更、已弃用变量和迁移指南的按时间顺序日志。
- **`build/make/README.md`** -- Make 层文档和链接。
- **`build/soong/docs/best_practices.md`** -- 编写 Android.bp 文件的最佳实践，包括如何移除条件语句。
- **`build/soong/docs/selects.md`** -- select 语句（新的条件机制）的详细文档。
- **`build/soong/docs/perf.md`** -- 构建性能优化指南。
- **`build/soong/docs/compdb.md`** -- 为 IDE 集成（VSCode、CLion 等）生成 compile_commands.json。
- **`prebuilts/clang/host/linux-x86/kleaf/README.md`** -- 用于内核构建的 Kleaf 工具链文档。

### 外部资源

- **Android 源代码网站：** https://source.android.com/setup/build
  -- 构建 AOSP 的官方入门指南。
- **Android 构建参考：** https://source.android.com/setup/build/building
  -- 逐步构建说明。
- **APEX 文档：** https://source.android.com/devices/tech/ota/apex
  -- 官方 APEX 架构与开发指南。
- **GKI 文档：** https://source.android.com/devices/architecture/kernel/generic-kernel-image
  -- 通用内核映像（Generic Kernel Image）架构。
- **Project Treble：** https://source.android.com/devices/architecture
  -- vendor/system 分区分离架构。
- **Repo 工具仓库：** https://gerrit.googlesource.com/git-repo/
  -- repo 工具的源代码与文档。
- **Ninja 构建系统：** https://ninja-build.org/
  -- Ninja 的文档与设计理念。
- **Bazel 文档：** https://bazel.build/
  -- 全面的 Bazel 构建系统文档。
- **Gerrit 代码审查：** https://android-review.googlesource.com/
  -- AOSP 代码审查平台。
- **Android CI：** https://ci.android.com/
  -- 持续集成看板，展示最新构建状态。
- **Android 代码搜索：** https://cs.android.com/
  -- 基于 Web 的整个 AOSP 树代码搜索。

### 生成文档

构建完成后，以下额外资源可用：

```bash
# Module type reference (HTML)
m soong_docs
# Output: out/soong/docs/soong_build.html

# Module dependency graph (JSON)
m json-module-graph
# Output: out/soong/module_graph.json

# Module info database
m module-info
# Output: out/target/product/<device>/module-info.json

# Installed file list
# Output: out/target/product/<device>/installed-files.txt
```

---
## 2.14 动手试一试：为模拟器构建 AOSP

本节提供从源码构建 AOSP 并在 Android 模拟器上运行的逐步指南。这是获得可运行的 AOSP 构建并开始进行修改的最快方法。

### 2.14.1 系统准备

**第 1 步：确保你具备前提条件。**

你需要一台 Linux 机器（推荐 Ubuntu 22.04 LTS），至少 32 GB 内存，400 GB 可用磁盘空间（强烈推荐 SSD）和多核 CPU。

```bash
# Install required packages (Ubuntu/Debian)
sudo apt-get update
sudo apt-get install -y git-core gnupg flex bison build-essential \
  zip curl zlib1g-dev libc6-dev-i386 libncurses5 \
  lib32z1-dev libgl1-mesa-dev libxml2-utils xsltproc unzip \
  fontconfig python3 python3-pip openjdk-21-jdk

# Install repo
mkdir -p ~/bin
curl https://storage.googleapis.com/git-repo-downloads/repo > ~/bin/repo
chmod a+x ~/bin/repo
export PATH=~/bin:$PATH

# Configure git (required by repo)
git config --global user.name "Your Name"
git config --global user.email "you@example.com"
```

**第 2 步：创建工作目录。**

```bash
# Create the AOSP directory (needs 400+ GB of free space)
mkdir -p ~/aosp
cd ~/aosp
```

### 2.14.2 获取源码

**第 3 步：初始化 repo 工作区。**

```bash
# Initialize with the latest release branch
repo init -u https://android.googlesource.com/platform/manifest \
  -b android17-release

# For a faster initial sync, use partial clones:
# repo init -u https://android.googlesource.com/platform/manifest \
#   -b android17-release \
#   --partial-clone \
#   --clone-filter=blob:limit=10M
```

**第 4 步：同步源码。**

```bash
# Full sync -- this takes 1-3 hours on a good connection
repo sync -c -j$(nproc) --no-tags

# For subsequent syncs (much faster):
# repo sync -c -j$(nproc) --no-tags --optimized-fetch
```

### 2.14.3 设置构建环境

**第 5 步：source `envsetup.sh`。**

```bash
# Must be run from the root of the AOSP tree
source build/envsetup.sh
```

你将看到类似以下的输出：

```
including device/generic/goldfish/vendorsetup.sh
including device/google/cuttlefish/vendorsetup.sh
...
```

**第 6 步：使用 `lunch` 选择构建目标。**

对于模拟器，使用以下目标之一：

```bash
# ARM64 emulator (recommended for Apple Silicon Macs or ARM servers)
lunch aosp_arm64-trunk_staging-eng

# x86_64 emulator (recommended for Intel/AMD hosts -- faster emulation)
lunch sdk_phone64_x86_64-trunk_staging-eng

# Shorthand (uses defaults: trunk_staging release, eng variant)
lunch aosp_arm64
```

输出将显示构建配置：

```
============================================
PLATFORM_VERSION_CODENAME=Baklava
PLATFORM_VERSION=17
PRODUCT_SOONG_NAMESPACES=...
TARGET_PRODUCT=aosp_arm64
TARGET_BUILD_VARIANT=eng
TARGET_ARCH=arm64
TARGET_ARCH_VARIANT=armv8-a
TARGET_CPU_VARIANT=generic
HOST_OS=linux
HOST_OS_EXTRA=...
HOST_ARCH=x86_64
OUT_DIR=out
============================================
```

### 2.14.4 构建

**第 7 步：启动构建。**

```bash
# Build everything (the "droid" target is the default)
m -j$(nproc)

# Or equivalently:
m droid -j$(nproc)
```

`-j` 标志控制并行度。在配备 64 GB 内存的 16 核机器上，首次构建大约需要 2～4 小时。后续的增量构建会快得多（小改动只需几分钟）。

**构建进度**以紧凑格式显示：

```
[  1% 245/24532] //frameworks/base/core/java:framework-minus-apex
[  2% 489/24532] //external/protobuf:libprotobuf-java-nano
...
[ 99% 24500/24532] //build/make/target/product:system_image
[100% 24532/24532] Build completed successfully
```

**常用构建目标：**

| 目标 | 构建内容 |
|--------|----------------|
| `m` 或 `m droid` | 完整平台构建（所有镜像） |
| `m systemimage` | 仅系统（system）镜像 |
| `m vendorimage` | 仅供应商（vendor）镜像 |
| `m bootimage` | 仅启动（boot）镜像 |
| `m Settings` | 仅“设置”应用模块 |
| `m framework-minus-apex` | 仅框架 JAR |
| `m nothing` | 仅运行构建系统设置（不编译） |
| `m clean` | 删除整个 out/ 目录 |

**第 8 步：验证构建产物。**

```bash
ls out/target/product/generic_arm64/

# You should see:
# android-info.txt  boot.img  ramdisk.img  super.img
# system.img  userdata.img  vendor.img  vendor_boot.img
# ...
```

### 2.14.5 运行模拟器

**第 9 步：启动模拟器。**

```bash
# The emulator command is available after lunch
emulator
```

模拟器将：

1. 在 `$ANDROID_PRODUCT_OUT` 中定位构建的镜像
2. 启动基于 QEMU 的虚拟机
3. 使用你刚刚构建的镜像启动 Android

实用的模拟器标志：

```bash
# Specify RAM size
emulator -memory 4096

# Disable GPU acceleration (if you have driver issues)
emulator -gpu swiftshader_indirect

# Use a specific skin/resolution
emulator -skin 1080x1920

# Enable verbose kernel logs
emulator -show-kernel

# Wipe user data (fresh start)
emulator -wipe-data

# Run headless (no GUI window)
emulator -no-window
```

### 2.14.6 进行修改并重新构建

**第 10 步：进行修改并增量构建。**

从源码构建的强大之处在于能够修改任何内容。例如，添加系统属性：

```bash
# Edit a file
vi frameworks/base/core/java/android/os/Build.java

# Rebuild just the affected module
m framework-minus-apex

# Or rebuild everything (Ninja will only rebuild what changed)
m
```

对于系统应用的修改：

```bash
# Edit Settings source
vi packages/apps/Settings/src/com/android/settings/Settings.java

# Rebuild just Settings
m Settings

# Push the rebuilt APK to a running emulator
adb install -r out/target/product/generic_arm64/system/priv-app/Settings/Settings.apk

# Or reboot the emulator to pick up all changes
adb reboot
```

### 2.14.7 调试构建失败

由于代码库规模庞大，AOSP 中的构建失败可能令人生畏。以下是诊断常见问题的策略：

**缺少依赖项：**
```
error: frameworks/base/core/java/android/os/Foo.java:5: error: cannot find symbol
  import com.android.internal.bar.Baz;
```

这通常意味着模块的 `Android.bp` 文件中缺少某个依赖项。检查哪个模块提供了缺失的类：

```bash
# Search for the class definition
grep -rn "class Baz" frameworks/ --include="*.java"

# Or use the module index
allmod | grep -i baz
```

**Soong/Blueprint 解析错误：**
```
error: build/soong/cc/cc.go:123: module "libfoo": depends on "libbar" which
is not visible to this module
```

这是一个可见性（visibility）错误。被依赖的模块需要将依赖模块的包添加到其 `visibility` 列表中。

**Ninja 执行错误：**
```
FAILED: out/soong/.intermediates/...
clang: error: ...
```

编译器实际报错会在输出中。你可以直接重新运行失败的命令：

```bash
# Show the exact command that failed
showcommands <target> 2>&1 | grep FAILED -A 5
```

**构建期间内存不足：**

如果 Ninja 被 OOM killer 终止，请降低并行度：

```bash
# Limit to 8 parallel jobs (instead of auto-detecting CPU count)
m -j8

# Or set a memory limit per job
export NINJA_STATUS="[%f/%t %r] "
```

**陈旧的构建输出：**

如果你怀疑构建缓存已损坏：

```bash
# Delete Soong intermediates for a specific module
rm -rf out/soong/.intermediates/frameworks/base/core/java/framework-minus-apex/

# Or delete all intermediates (forces full rebuild)
m clean

# Nuclear option: delete everything
rm -rf out/
```

### 2.14.8 调试 Soong 本身

当你需要理解或修改构建系统本身时，Soong 提供了内置的调试支持。

**生成文档：**
```bash
m soong_docs
# Opens at: out/soong/docs/soong_build.html
```

这会为所有已注册的模块类型及其属性生成 HTML 文档。

**使用 Delve 调试：**

来自 `build/soong/README.md`：

```bash
# Debug soong_build (the main Soong binary)
SOONG_DELVE=5006 m nothing

# Debug only specific steps
SOONG_DELVE=2345 SOONG_DELVE_STEPS='build,modulegraph' m

# Debug soong_ui (the build driver)
SOONG_UI_DELVE=5006 m nothing
```

然后连接调试器（例如 IntelliJ IDEA 或 `dlv connect :5006`）。

**查询模块图：**

```bash
# Generate the module graph
m json-module-graph

# Generate queryable module info
m module-info

# The output is at:
# out/target/product/<device>/module-info.json
```

`module-info.json` 文件包含构建中每个模块的机器可读信息，包括路径、依赖项和安装位置。

### 2.14.9 使用 Cuttlefish 替代 Goldfish

虽然本章主要介绍 Goldfish 模拟器（传统的 AOSP 模拟器），但 Google 也维护着 **Cuttlefish** —— 一种在云友好环境中运行的虚拟设备：

```bash
# Build for Cuttlefish
lunch aosp_cf_x86_64_phone trunk_staging eng
m

# Launch Cuttlefish (requires specific host setup)
launch_cvd
```

Cuttlefish 的优势：

- 作为真正的虚拟机运行（使用 KVM/crosvm）
- 更精确的硬件模拟
- 更适合 CI/CD 流水线
- 支持多个并发实例
- 可在服务器上无头运行

Cuttlefish 的劣势：

- 需要更多的主机设置
- 需要 KVM 支持
- 不如 Goldfish 模拟器那样随处可用

### 2.14.10 实用的开发命令

在 source `envsetup.sh` 并运行 `lunch` 之后，有许多便捷命令可用：

```bash
# Navigate the tree
croot                    # cd to tree root
gomod <module>          # cd to a module's directory
godir <pattern>         # cd to a directory matching a pattern

# Query the build system
get_build_var TARGET_PRODUCT     # Print a build variable
get_build_var PRODUCT_OUT        # Print the output directory
pathmod <module>                 # Print a module's source path
outmod <module>                  # Print a module's output path
allmod                           # List all modules
refreshmod                       # Refresh the module index

# Search the source tree
cgrep <pattern>         # Search C/C++ files
jgrep <pattern>         # Search Java files
resgrep <pattern>       # Search resource XML files
sgrep <pattern>         # Search all source files

# Debug and inspect
showcommands <target>   # Show Ninja commands for a target
aninja                  # Run Ninja directly with arguments
```

### 2.14.11 构建性能建议

1. **使用 SSD。** 构建过程涉及数百万次小 I/O 操作。SSD 相比 HDD 可能带来 2～5 倍的速度差异。

2. **最大化内存。** 推荐 64 GB。如果只有 32 GB，你可能需要在 16 核机器上限制并行度（使用 `-j8` 而不是 `-j$(nproc)`）。

3. **使用 `ccache`。** `ccache` 工具可缓存编译结果：
   ```bash
   export USE_CCACHE=1
   export CCACHE_EXEC=/usr/bin/ccache
   export CCACHE_DIR=~/.ccache
   ccache -M 100G  # Set cache size
   ```

4. **使用单独的输出目录。** 如果你的源码位于网络驱动器上，请将输出放在本地 SSD 上：
   ```bash
   export OUT_DIR=/local/ssd/aosp-out
   ```

5. **考虑 `--skip-soong-tests`。** 在开发期间，你可以跳过测试生成：
   ```bash
   m --skip-soong-tests
   ```

6. **使用增量构建。** 首次全量构建之后，后续构建仅重新编译发生更改的模块。Ninja 在检测需要重新构建的内容方面非常高效。

7. **针对聚焦的开发使用 `mm`。** 当在单个模块上工作时，`mm` 比 `m` 快得多，因为它跳过了 Kati 阶段。

### 2.14.12 增量开发工作流程

在日常开发中，典型的工作流程是：

```mermaid
graph TB
    subgraph "Initial Setup (once)"
        S1[repo init + sync]
        S2[source envsetup.sh]
        S3[lunch target]
        S4[m -- full build]
        S1 --> S2 --> S3 --> S4
    end

    subgraph "Development Loop (repeated)"
        D1[Edit source files]
        D2[m -- incremental build]
        D3[Test on emulator]
        D4[Debug and iterate]

        D1 --> D2 --> D3 --> D4 --> D1
    end

    subgraph "Testing"
        T1[atest -- run tests]
        T2[adb shell -- manual testing]
        T3[CTS/VTS -- compliance testing]
    end

    S4 --> D1
    D3 --> T1
    D3 --> T2

    style S4 fill:#4a90d9,color:#fff
    style D2 fill:#50b848,color:#fff
    style T1 fill:#e8a838,color:#fff
```

**atest 工具：**

`atest` 是 AOSP 的测试运行器，可自动发现、构建和运行测试：

```bash
# Run all tests for a module
atest SettingsTests

# Run a specific test class
atest SettingsTests:com.android.settings.wifi.WifiSettingsTest

# Run tests with verbose output
atest -v FrameworksCoreTests

# List available tests
atest --list-modules
```

**推送单个文件：**

为了快速迭代，你可以将单个文件推送到正在运行的设备，而无需重新构建：

```bash
# Push a rebuilt shared library
adb push out/target/product/generic_arm64/system/lib64/libfoo.so /system/lib64/

# Push a rebuilt app
adb install -r out/target/product/generic_arm64/system/app/Settings/Settings.apk

# Restart the system server to pick up framework changes
adb shell stop && adb shell start

# Or reboot entirely
adb reboot
```

注意：直接推送文件仅适用于系统分区可写的 `eng` 或 `userdebug` 构建（或者你可以使用 `adb remount`）。

### 2.14.13 理解构建输出消息

在构建过程中，Soong 以紧凑格式打印进度。理解这些消息有助于诊断构建花费时间的地方：

```
[ 47% 11523/24532] //frameworks/base/core/java:framework-minus-apex metalava ...
```

各字段含义：

- `47%` —— 已完成的构建边百分比
- `11523/24532` —— 已完成的边数 / 总边数
- `//frameworks/base/core/java:framework-minus-apex` —— 正在构建的模块
- `metalava` —— 正在运行的工具（metalava 是 API 文档工具）

如果构建在某个百分比处看似卡住了，很可能是在等待一个耗时较长的操作完成。常见的瓶颈包括：

- **D8/R8 dexing：** 将 Java 字节码转换为 DEX 格式
- **Metalava：** API 兼容性检查
- **链接大型二进制文件：** 尤其是框架 JAR
- **镜像构建：** 创建文件系统镜像

你可以在构建过程中按下任意键来查看当前正在运行的操作（Ninja 会打印活动中的操作）。

### 2.14.14 并行构建配置

AOSP 构建支持多种并行度控制：

```bash
# Ninja parallelism (number of simultaneous build actions)
m -j$(nproc)              # Use all CPU cores (default)
m -j8                     # Limit to 8 parallel actions
m -j1                     # Sequential build (for debugging)

# Soong parallelism (internal to the build system setup)
# Controlled automatically based on available resources

# Java compilation sharding (in Android.bp)
android_library {
    name: "Settings-core",
    javac_shard_size: 50,  // Compile in shards of 50 files
}
```

最佳的 `-j` 值取决于你的机器：

- 拥有 64 GB 以上内存：使用 `-j$(nproc)` 或更高
- 拥有 32 GB 内存：使用 `-j$(( $(nproc) / 2 ))`
- 拥有 16 GB 内存：使用 `-j4` 到 `-j8`

瓶颈往往是内存，而非 CPU。每个编译器实例可能使用 1～2 GB 内存，因此使用 32 GB 内存时，你可以安全地运行大约 16 个并行编译作业。

---
## 概述

本章介绍了 AOSP 构建的完整生命周期，从获取源代码到在模拟器上运行结果。以下是要点：

```mermaid
graph LR
    subgraph "Source Management"
        REPO[repo tool]
        MANIFEST[Manifest XML]
        GIT[Git repositories]
    end

    subgraph "Build System"
        BP["Blueprint<br/>Generic framework"]
        SOONG["Soong<br/>Android-specific"]
        MAKE["Make/Kati<br/>Product config + legacy"]
        NINJA["Ninja<br/>Execution"]
    end

    subgraph "Configuration"
        ENVSETUP[envsetup.sh]
        LUNCH[lunch command]
        PRODUCT[Product .mk files]
        BOARD[BoardConfig.mk]
    end

    subgraph "Outputs"
        IMAGES[Partition images]
        APEX_OUT[APEX packages]
    end

    REPO --> GIT
    MANIFEST --> REPO
    ENVSETUP --> LUNCH
    LUNCH --> PRODUCT
    PRODUCT --> BOARD

    BP --> SOONG
    SOONG --> NINJA
    MAKE --> NINJA
    BOARD --> MAKE
    NINJA --> IMAGES
    NINJA --> APEX_OUT

    style BP fill:#4a90d9,color:#fff
    style SOONG fill:#50b848,color:#fff
    style MAKE fill:#e8a838,color:#fff
    style NINJA fill:#d94a4a,color:#fff
```

**需要记住的关键文件：**

| 文件 | 用途 |
|------|---------|
| `.repo/manifests/default.xml` | 定义所有仓库的清单文件 |
| `build/make/envsetup.sh` | Shell 环境设置（1,210 行） |
| `build/soong/soong_ui.bash` | 构建系统入口点 |
| `build/soong/README.md` | Soong/Android.bp 参考文档 |
| `build/blueprint/context.go` | Blueprint 核心（6,486 行） |
| `build/make/core/envsetup.mk` | 核心构建变量设置 |
| `build/make/core/config.mk` | 构建配置入口点 |
| `build/make/target/product/*.mk` | 通用产品定义 |
| `build/soong/apex/apex.go` | APEX 构建逻辑（3,096 行） |
| `prebuilts/clang/host/linux-x86/kleaf/` | 内核构建工具链规则 |

**构建系统做的三件事：**

1. **解析**数千个 `Android.bp` 和 `Android.mk` 文件，构建树中所有模块的依赖关系图。
2. **配置**构建，根据所选的产品、架构和变体，使用产品 makefile 和板级配置。
3. **执行**构建，通过 Ninja 协调 C/C++、Java、Kotlin、Rust 等语言的并行编译，然后将结果组装成可刷写的分区镜像。

在下一章中，我们将探索 Android 的运行时架构——当这些镜像在设备上启动时会发生什么，从引导加载程序（bootloader）通过 `init` 进程直到完全运行的 Android 系统。