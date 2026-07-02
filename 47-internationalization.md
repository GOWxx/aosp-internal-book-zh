# 第 47 章：国际化

Android 运行在地球上几乎每个国家超过三十亿台设备上。用户阅读阿拉伯文、中文、天城文、泰文、韩文以及数百种其他文字。他们期望日期、数字、货币和排序顺序遵循本地惯例。他们在单次会话中就能切换多种语言。支持所有这些——正确、高效且无需应用开发者成为 Unicode 专家——是平台技术难度最高的方面之一。

本章深入探讨使这一切成为可能的国际化（i18n）基础设施。我们将追溯从提供 Unicode 算法的 ICU 库，到跟踪用户偏好的语言环境管理系统，选择特定语言环境资源的资源限定符机制，从右到左（RTL）布局系统，为地球上每种文字进行字形整形和渲染的文本渲染管线，以及提供实际字形轮廓的字体系统的路径。

---
## 47.1 Android 开放源代码项目中的 ICU

「Unicode 国际化组件（International Components for Unicode，ICU）」库是 Android 中几乎所有国际化的基础。它提供了 Unicode 字符属性、正规化、排序、日期/时间格式、数字格式、音译、断词迭代和正则表达式支持。没有 ICU，Android 将无法正确排序德文姓名列表、将泰语句子切分为单词，或者格式化日语日期。

Android 17 搭载了 **ICU 78.3**，它实现了 **Unicode 17.0** 和 **CLDR 48.2** 区域数据集。版本常量定义在 `external/icu/icu4c/source/common/unicode/uvernum.h` 中：

```c
// external/icu/icu4c/source/common/unicode/uvernum.h
#define U_ICU_VERSION_MAJOR_NUM 78
#define U_ICU_VERSION_MINOR_NUM 3
#define U_ICU_VERSION_PATCHLEVEL_NUM 0
#define U_ICU_VERSION "78.3"
#define U_ICU_VERSION_SHORT "78"
```

Unicode 版本在 `external/icu/icu4c/source/common/unicode/uchar.h` 中固定：

```c
// external/icu/icu4c/source/common/unicode/uchar.h
#define U_UNICODE_VERSION "17.0"
```

与之前的发布版本（搭载 ICU 77）相比，这是一个重大升级。第 47.8 节详细说明了此次升级带来的变化：新的 Unicode 17.0 码点和表情符号、刷新后的 CLDR 排序和格式化数据，以及更新的时区规则。由于 ICU 位于 i18n APEX 中（见 47.1.3），新数据可以通过 Mainline 更新而不是完整平台 OTA 到达设备。

### 47.1.1 源代码布局

ICU 在 AOSP 中位于 `external/icu/` 目录下。该目录相当庞大：

```
external/icu/
    icu4c/           # C/C++ implementation (libicuuc, libicui18n)
      source/
        common/      # Unicode fundamentals: properties, normalization, break iteration
          unicode/   # Public headers (uchar.h, ustring.h, ubidi.h, unorm2.h, ...)
        i18n/        # Higher-level services: collation, formatting, transliteration
        data/        # Compiled ICU data (.dat files)
        io/          # ICU I/O (rarely used on Android)
    icu4j/           # Java implementation (the upstream ICU4J project)
    android_icu4j/   # Android's forked/curated subset of ICU4J
      src/main/java/android/icu/
        text/        # BreakIterator, Collator, Normalizer2, DateFormat, NumberFormat, ...
        util/        # ULocale, Calendar, TimeZone, ...
        lang/        # UCharacter (character properties)
        number/      # Modern number formatting (NumberFormatter)
        message2/    # MessageFormat 2.0 (technology preview)
        segmenter/   # Modern segmentation API (internal/@hide on Android)
        impl/        # Internal implementation classes
    android_icu4c/   # Android-specific ICU4C wrappers
    libandroidicu/   # Shared library exposing stable ICU4C APIs to the NDK
    libandroidicuinit/ # Initialization shim for libandroidicu
    libicu/          # Thin shim for platform-internal ICU usage
    build/           # Build rules for ICU data subsetting
    tools/           # Scripts for ICU version upgrades
```

**源码路径**：`external/icu/`

### 47.1.2 双实现：ICU4C 和 ICU4J

Android 同时提供了 C/C++（ICU4C）和 Java（ICU4J）两种实现：

| 库 | 语言 | AOSP 路径 | 消费者 |
|---------|----------|-----------|-----------|
| `libicuuc.so` | C/C++ | `external/icu/icu4c/source/common/` | Minikin、HarfBuzz、Skia、原生服务 |
| `libicui18n.so` | C/C++ | `external/icu/icu4c/source/i18n/` | 原生格式化、排序 |
| `android.icu.*` | Java | `external/icu/android_icu4j/` | 框架、通过 SDK 的应用 |
| `libandroidicu.so` | C（稳定） | `external/icu/libandroidicu/` | NDK 应用 |

原生库是关键路径依赖。每个文本布局操作——从测量 `TextView` 到将段落拆分为行——都要经过 HarfBuzz，而 HarfBuzz 又会调用 ICU4C 进行 Unicode 字符属性和双向分析。

### 47.1.3 ICU 数据

ICU 的运行时行为由一个编译后的数据文件驱动，该文件包含区域规则、字符属性表、断词迭代器规则、排序定制和音译转换。在 AOSP 中，这些数据位于：

```
external/icu/icu4c/source/data/
```

在构建时，数据被编译成一个 `.dat` 文件，并安装在设备的 `/apex/com.android.i18n/etc/icu/icudt<major>l.dat` 路径下——在 Android 17 上，该文件是 `icudt78l.dat`，对应 ICU 主版本 78。确切路径由 `external/icu/android_icu4j/testing/src/android/icu/extratest/platform/AndroidDataFilesTest.java` 断言，该文件将其构建为 `"/apex/com.android.i18n/etc/icu/icudt" + VersionInfo.ICU_VERSION.getMajor() + "l.dat"`。自 Android 10 起，ICU 作为 **i18n APEX 模块**（`com.android.i18n`）的一部分交付，这使得 ICU 数据和代码可以独立于完整平台 OTA 更新进行更新。

```mermaid
graph TD
    subgraph "i18n APEX Module"
        ICU_DATA["ICU Data (.dat)"]
        ICU4C_LIB["libicuuc.so + libicui18n.so"]
        ICU4J_LIB["android.icu.* (Java)"]
        LIBANDROIDICU["libandroidicu.so (NDK)"]
    end

    subgraph "Consumers"
        HARFBUZZ["HarfBuzz (text shaping)"]
        MINIKIN["Minikin (font selection/layout)"]
        SKIA["Skia (rendering)"]
        FRAMEWORK["Java Framework (DateFormat, etc.)"]
        NDK_APPS["NDK Applications"]
        SDK_APPS["SDK Applications"]
    end

    ICU4C_LIB --> HARFBUZZ
    ICU4C_LIB --> MINIKIN
    ICU4C_LIB --> SKIA
    ICU4J_LIB --> FRAMEWORK
    LIBANDROIDICU --> NDK_APPS
    ICU4J_LIB --> SDK_APPS
    ICU_DATA --> ICU4C_LIB
    ICU_DATA --> ICU4J_LIB
```

### 47.1.4 Unicode 字符属性

最基础的 ICU 服务便是字符属性查找。给定一个 Unicode 码点，ICU 可以告诉你它的通用类别（字母、数字、标点）、双向类别（从左到右、从右到左、阿拉伯数字）、所属文字（拉丁、汉字、天城文）、是否为表情符号，以及其他数十种属性。

C API 定义在 `external/icu/icu4c/source/common/unicode/uchar.h` 中。关键函数包括：

```c
// Get the general category of a code point
int8_t u_charType(UChar32 c);

// Check if a code point has a specific binary property
UBool u_hasBinaryProperty(UChar32 c, UProperty which);

// Get the bidirectional class
UCharDirection u_charDirection(UChar32 c);

// Get the script of a code point
UScriptCode uscript_getScript(UChar32 c, UErrorCode *pErrorCode);
```

Java 等效类是 `android.icu.lang.UCharacter`：

```java
// Get the general category
int type = UCharacter.getType(codePoint);

// Check bidirectional class
int dir = UCharacter.getDirection(codePoint);

// Check if a character is a letter
boolean isLetter = UCharacter.isLetter(codePoint);
```

这些属性查找对性能至关重要。单个混合了阿拉伯文和拉丁文的段落，在双向分析和造型过程中可能需要数千次属性查找。ICU 将数据存储在紧凑的字典树结构（UTrie2）中，提供 O(1) 的查找时间。

### 47.1.5 文本正规化（Text Normalization）

Unicode 允许同一视觉文本以多种方式编码。字母 "ä" (U+00E4) 也可以表示为 "a" (U+0061) 后跟一个组合分音符 (U+0308)。正规化将文本转换为一种规范形式，使得等效的序列比较起来相等。

ICU 提供了四种正规化形式：

| 形式 | 名称 | 描述 |
|------|------|-------------|
| NFC | 规范分解 + 组合 | 尽可能组合字符（最常见） |
| NFD | 规范分解 | 将所有字符分解为基本字符 + 组合符号 |
| NFKC | 兼容分解 + 组合 | 同时分解兼容字符 |
| NFKD | 兼容分解 | 完全分解，包括兼容字符 |

C API 位于 `external/icu/icu4c/source/common/unicode/unorm2.h`：

```c
const UNormalizer2 *nfc = unorm2_getNFCInstance(&status);
int32_t len = unorm2_normalize(nfc, src, srcLen, dst, dstCap, &status);
UBool isNormalized = unorm2_isNormalized(nfc, src, srcLen, &status);
```

Minikin 的 `FontCollection` 在执行字体回退时使用正规化。当一个字符在首选字体中未找到时，Minikin 可能会分解它（使用 NFD），然后分别查找基本字符和组合符号。这在 FontCollection 实现的 include 中可见：

```cpp
// frameworks/minikin/libs/minikin/FontCollection.cpp
#include <unicode/unorm2.h>
```

### 47.1.6 排序（Collation）

正确排序文本远比比较字节值复杂。德语在电话簿排序中将 "ä" 视为 "ae" 的等价物。瑞典语将 "ö" 排在 "z" 之后。日语根据汉字的读音有多种排序顺序。

ICU 的排序引擎（位于 `external/icu/icu4c/source/i18n/`）通过特定区域的定制支持所有这些规则。Java API 为：

```java
import android.icu.text.Collator;

Collator collator = Collator.getInstance(Locale.GERMAN);
int result = collator.compare("Muller", "Mueller"); // locale-aware comparison
```

### 47.1.7 断词迭代（Break Iteration）

断词迭代识别文本中的边界：字符、词、句子和行的起止位置。对于像英语这样以空格分隔的语言来说这很简单，但对于像泰语、老挝语、高棉语、汉语和日语这类词之间不使用空格的语言则至关重要。

ICU 提供了五种类型的断词迭代器：

```java
import android.icu.text.BreakIterator;

// Word boundaries (critical for Thai, Khmer, Lao, Myanmar)
BreakIterator wordIter = BreakIterator.getWordInstance(Locale.THAI);
wordIter.setText(thaiText);

// Line break opportunities (used by Minikin's line breaker)
BreakIterator lineIter = BreakIterator.getLineInstance(locale);

// Sentence boundaries (used for triple-click selection)
BreakIterator sentIter = BreakIterator.getSentenceInstance(locale);

// Character (grapheme cluster) boundaries
BreakIterator charIter = BreakIterator.getCharacterInstance(locale);
```

`BreakIterator` 的源代码位于：

- Java：`external/icu/android_icu4j/src/main/java/android/icu/text/BreakIterator.java`
- C：`external/icu/icu4c/source/common/unicode/brkiter.h`

行断词迭代器尤为重要，因为 Minikin 在段落布局期间会调用它来确定行可以在何处断开。

### 47.1.8 日期、时间和数字格式化

ICU 提供区域感知的日期、时间、数字和货币格式化：

```java
import android.icu.text.DateFormat;
import android.icu.text.NumberFormat;
import android.icu.number.NumberFormatter;

// Date formatting
DateFormat df = DateFormat.getDateInstance(DateFormat.LONG, Locale.JAPAN);
String formatted = df.format(new Date()); // "2026年3月18日"

// Number formatting
NumberFormat nf = NumberFormat.getInstance(Locale.GERMANY);
String num = nf.format(1234567.89); // "1.234.567,89"

// Modern number formatter (ICU 60+)
String currency = NumberFormatter.withLocale(Locale.US)
    .unit(Currency.getInstance("USD"))
    .format(42.99)
    .toString(); // "$42.99"
```

这些类位于 `external/icu/android_icu4j/src/main/java/android/icu/text/` 和 `external/icu/android_icu4j/src/main/java/android/icu/number/`。

### 47.1.9 ICU 版本管理

ICU 会定期更新以跟踪新的 Unicode 发布。升级过程记录在 `external/icu/icu_version_upgrade.md` 中，涉及：

1. 导入新的上游 ICU 发布版本
2. 重新生成 Android 特定的数据子集
3. 更新 `android_icu4j` 和 `android_icu4c` 封装器
4. 运行 CTS 和 ICU 一致性测试
5. 更新 i18n APEX 模块

由于 ICU 作为 APEX 发布，更新可以在无需完整平台 OTA 的情况下到达设备。这对于添加新表情符号、新文字或修正排序规则的 Unicode 版本升级至关重要。

```mermaid
flowchart LR
    A["Upstream ICU Release<br/>(unicode.org)"] --> B["Import to<br/>external/icu/"]
    B --> C["Regenerate<br/>Android Data Subset"]
    C --> D["Update android_icu4j<br/>& android_icu4c"]
    D --> E["Run CTS +<br/>ICU Conformance Tests"]
    E --> F["Build & Ship<br/>i18n APEX Update"]
    F --> G["Devices Updated<br/>via Mainline"]
```

---
## 47.2 语言区域管理

语言区域（Locale）是语言、文字、区域和变体的组合，决定了文本的处理、格式化和显示方式。Android 的区域设置管理系统会追踪用户偏好，将其应用于框架，并公开 API 供应用查询和响应区域设置变更。

### 47.2.1 LocaleList：有序的区域设置偏好

从 Android 7.0（API 24）开始，平台支持一个*有序列表*的首选区域设置，而非单一区域设置。用户可能首选法语，其次英语，再次德语。当某资源无法以法语提供时，系统会在尝试德语之前回退到英语。

`LocaleList` 类定义在：

**源路径**：`frameworks/base/core/java/android/os/LocaleList.java`

```java
// frameworks/base/core/java/android/os/LocaleList.java
public final class LocaleList implements Parcelable {
    private final Locale[] mList;
    private final String mStringRepresentation;

    public Locale get(int index) {
        return (0 <= index && index < mList.length) ? mList[index] : null;
    }

    public int size() {
        return mList.length;
    }

    public boolean isEmpty() {
        return mList.length == 0;
    }
    // ...
}
```

`LocaleList` 是一个不可变的、可打包的 `java.util.Locale` 对象列表。其字符串表示是由逗号分隔的 BCP-47 语言标签列表（例如 `"fr-FR,en-US,de-DE"`）。

### 47.2.2 系统区域设置与应用区域设置

Android 区分两种区域设置作用域：

```mermaid
graph TD
    subgraph "System Level"
        SYS_LOCALE["System LocaleList<br/>(Settings > Languages)"]
        SYS_LOCALE --> CONFIG["Configuration.getLocales()"]
        CONFIG --> RESOURCES["Resource Resolution"]
    end

    subgraph "App Level (API 33+)"
        APP_LOCALE["Per-App Locale<br/>(LocaleManager)"]
        APP_LOCALE --> APP_CONFIG["App Configuration Override"]
        APP_CONFIG --> RESOURCES
    end

    subgraph "Process Level"
        JAVA_LOCALE["Locale.getDefault()"]
        ICU_LOCALE["ULocale.getDefault()"]
        SYS_LOCALE --> JAVA_LOCALE
        SYS_LOCALE --> ICU_LOCALE
    end
```

1. **系统区域设置**：用户在设置中设置，存储在 `persist.sys.locale`（旧版）和系统的 `Configuration` 中。默认应用于所有应用。

2. **按应用区域设置**：在 Android 13（API 33）中通过 `LocaleManager` 引入。允许单个应用使用与系统默认不同的区域设置。

### 47.2.3 LocaleManager 与 LocaleManagerService

`LocaleManager` API 允许应用查询和设置按应用区域设置：

```java
// Setting per-app locales (API 33+)
LocaleManager localeManager = getSystemService(LocaleManager.class);
localeManager.setApplicationLocales(LocaleList.forLanguageTags("ja-JP,en-US"));

// Getting per-app locales
LocaleList appLocales = localeManager.getApplicationLocales();
```

`LocaleManager` 还暴露系统区域设置列表（`getSystemLocales()` / `setSystemLocales()`），并允许应用通过 `setOverrideLocaleConfig(LocaleConfig)` 为其声明的支持区域设置提供运行时覆盖。覆盖的 `LocaleConfig` 让应用能够无需发布新版本即可扩大或缩小设置在「设置」中为该应用提供的语言列表；它在 `frameworks/base/core/java/android/app/LocaleConfig.java` 中静态声明。

服务端实现位于：

**源路径**：`frameworks/base/services/core/java/com/android/server/locales/LocaleManagerService.java`

```java
// frameworks/base/services/core/java/com/android/server/locales/LocaleManagerService.java
package com.android.server.locales;

/**
 * The implementation of ILocaleManager.aidl.
 *
 * This service is API entry point for storing app-specific UI locales
 * and an override LocaleConfig for a specified app.
 */
public class LocaleManagerService extends SystemService {
    // ...
}
```

该服务负责以下几项职责：

| 职责 | 描述 |
|---------------|-------------|
| 按应用区域设置存储 | 将区域设置偏好持久化到磁盘 |
| 配置覆盖 | 在应用启动时应用区域设置覆盖 |
| 备份/恢复 | 通过 `LocaleManagerBackupHelper` 备份区域设置偏好 |
| 包监控 | 通过 `LocaleManagerServicePackageMonitor` 追踪应用的安装/卸载 |
| LocaleConfig 覆盖 | 允许系统覆盖应用声明的支持区域设置 |

同一包（`frameworks/base/services/core/java/com/android/server/locales/`）中的支持文件：

- `LocaleManagerBackupHelper.java` – 备份代理集成
- `LocaleManagerServicePackageMonitor.java` – 追踪包的变更
- `LocaleManagerShellCommand.java` – `cmd locale_manager` shell 接口
- `LocaleManagerInternal.java` – 系统服务内部 API
- `SystemAppUpdateTracker.java` – 在系统应用更新后重新应用已存储的区域设置
- `AppLocaleChangedAtomRecord.java` / `AppSupportedLocalesChangedAtomRecord.java` – 当应用的区域设置或支持的区域设置配置发生变化时记录的 Statsd 原子记录

### 47.2.4 区域设置解析算法

当系统需要选择最佳区域设置来获取资源或提供服务时，它会运行一个协商算法：

```mermaid
flowchart TD
    A["User's LocaleList<br/>(e.g., fr-FR, en-US, de-DE)"] --> B["Candidate Locales<br/>(from app/resource)"]
    B --> C{"Exact match<br/>found?"}
    C -->|Yes| D["Use exact match"]
    C -->|No| E{"Language + Region<br/>match?"}
    E -->|Yes| F["Use language+region match"]
    E -->|No| G{"Language-only<br/>match?"}
    G -->|Yes| H["Use language match"]
    G -->|No| I{"Try next locale<br/>in user's list"}
    I -->|More locales| B
    I -->|Exhausted| J["Fall back to<br/>default resources"]
```

解析考虑以下因素：

1. **精确匹配**：语言、文字、区域都匹配
2. **文字感知回退**：`sr-Latn`（塞尔维亚语拉丁字母）不会回退到 `sr`（塞尔维亚语西里尔字母），因为文字不同
3. **区域回退**：`en-AU` 在 `en-US` 之前回退到 `en-GB`（因为澳大利亚英语更接近英国英语）
4. **宏区域支持**：`es-419`（拉丁美洲西班牙语）作为 `es-MX`、`es-AR` 等的回退

### 47.2.5 配置传播

当系统区域设置发生变化（或设置了按应用区域设置）时，变更会通过系统传播：

```mermaid
sequenceDiagram
    participant User as User/Settings
    participant AMS as ActivityManagerService
    participant WMS as WindowManagerService
    participant Process as App Process
    participant Resources as ResourcesImpl

    User->>AMS: updateConfiguration(newLocales)
    AMS->>AMS: Update global Configuration
    AMS->>WMS: Notify configuration change
    AMS->>Process: scheduleConfigurationChanged()
    Process->>Process: handleConfigurationChanged()
    Process->>Resources: updateConfiguration()
    Resources->>Resources: Flush resource caches
    Resources->>Resources: Reselect locale-specific resources
    Process->>Process: Recreate Activities (if needed)
```

如果 Activity 在其清单中声明了 `android:configChanges="locale"`，则它会收到 `onConfigurationChanged()` 调用。否则，Activity 会被销毁并使用新的区域设置重新创建。

### 47.2.6 BCP-47 语言标签

Android 在整个系统中使用 BCP-47（IETF 最佳当前实践 47）语言标签。这些标签具有结构化格式：

```
language[-script][-region][-variant][-extension]

Examples:
  en              English
  en-US           English (United States)
  zh-Hant-TW      Chinese (Traditional, Taiwan)
  sr-Latn         Serbian (Latin script)
  az-Cyrl-AZ      Azerbaijani (Cyrillic, Azerbaijan)
  en-u-nu-thai    English with Thai numerals (Unicode extension)
```

Java 中的 `Locale` 类解析和生成这些标签：

```java
Locale locale = Locale.forLanguageTag("zh-Hant-TW");
String language = locale.getLanguage();  // "zh"
String script   = locale.getScript();    // "Hant"
String region   = locale.getCountry();   // "TW"
String tag      = locale.toLanguageTag(); // "zh-Hant-TW"
```

ICU 的 `ULocale` 通过附加的 Unicode 扩展关键字（用于日历、排序、数字系统和其他偏好）扩展了这一功能。

### 47.2.7 区域设置变更广播

当系统区域设置发生变化时，平台会发送一条广播：

```java
// System broadcast for locale changes
Intent.ACTION_LOCALE_CHANGED  // "android.intent.action.LOCALE_CHANGED"
```

该广播会发送给所有正在运行和已注册的接收器。缓存了区域设置相关数据（格式化字符串、排序键等）的应用应监听此广播以使其缓存失效。
## 47.3 资源限定符（Resource Qualifiers）

Android 的资源系统允许应用为任何资源提供特定语言环境（locale）的替代方案：字符串、布局、可绘制对象、尺寸、样式等。该机制基于目录命名惯例以及编译时/运行时的解析系统。

### 47.3.1 限定符目录命名（Qualifier Directory Naming）

特定语言环境的资源放置在带有语言和区域限定符的目录中：

```
res/
  values/                   # Default (fallback) resources
    strings.xml
  values-fr/                # French
    strings.xml
  values-fr-rCA/            # French (Canada)
    strings.xml
  values-zh-rCN/            # Chinese (Simplified, China)
    strings.xml
  values-zh-rTW/            # Chinese (Traditional, Taiwan)
    strings.xml
  values-b+sr+Latn/         # Serbian (Latin script) -- BCP-47 format
    strings.xml
  layout/                   # Default layouts
    activity_main.xml
  layout-ar/                # Arabic-specific layout
    activity_main.xml
  layout-land/              # Landscape orientation
    activity_main.xml
  layout-ar-land/           # Arabic + landscape
    activity_main.xml
```

`b+` 前缀用于包含脚本子标签（script subtag）的 BCP-47 标签，旧的两位字母限定符格式无法表示这些标签。

### 47.3.2 限定符优先级（Qualifier Precedence）

当多个限定符维度适用时，Android 使用严格的消除算法来选择最佳匹配。语言环境限定符具有最高优先级之一：

| 优先级 | 限定符 | 示例 |
|--------|--------|------|
| 1 | MCC/MNC | `mcc310-mnc004` |
| 2 | 语言/区域（Language/Region） | `en-rUS`、`b+zh+Hant` |
| 3 | 布局方向（Layout direction） | `ldrtl`、`ldltr` |
| 4 | 最小宽度（Smallest width） | `sw600dp` |
| 5 | 可用宽度/高度（Available width/height） | `w720dp`、`h1024dp` |
| 6 | 屏幕尺寸（Screen size） | `small`、`normal`、`large`、`xlarge` |
| 7 | 屏幕纵横比（Screen aspect） | `long`、`notlong` |
| 8 | 圆形屏幕（Round screen） | `round`、`notround` |
| 9 | 广色域（Wide color gamut） | `widecg`、`nowidecg` |
| 10 | HDR | `highdr`、`lowdr` |
| 11 | 屏幕方向（Orientation） | `port`、`land` |
| 12 | UI 模式（UI mode） | `car`、`desk`、`television`、`watch` |
| 13 | 夜间模式（Night mode） | `night`、`notnight` |
| 14 | DPI | `ldpi`、`mdpi`、`hdpi`、`xhdpi`、`xxhdpi`、`xxxhdpi` |
| 15 | 触摸屏（Touchscreen） | `notouch`、`finger` |
| 16 | 键盘（Keyboard） | `keysexposed`、`keyshidden`、`keyssoft` |
| 17 | 输入法（Input method） | `nokeys`、`qwerty`、`12key` |
| 18 | 导航（Navigation） | `nonav`、`dpad`、`trackball`、`wheel` |
| 19 | API 级别（API level） | `v21`、`v26`、`v33` |

### 47.3.3 资源解析算法（Resource Resolution Algorithm）

资源选择算法在原生 `AssetManager` 和 Java 的 `ResourcesImpl` 类中实现。

**源码路径**：`frameworks/base/core/java/android/content/res/ResourcesImpl.java`

```mermaid
flowchart TD
    A["Request: R.string.hello"] --> B["Get current Configuration<br/>(locale, density, orientation, ...)"]
    B --> C["Enumerate all qualifying<br/>resource directories"]
    C --> D["Eliminate directories that<br/>contradict any qualifier"]
    D --> E["For each qualifier dimension<br/>(in precedence order):"]
    E --> F{"Does any remaining<br/>directory match<br/>this qualifier?"}
    F -->|Yes| G["Eliminate directories<br/>that do NOT match"]
    F -->|No| H["Keep all remaining<br/>directories"]
    G --> I{"More qualifier<br/>dimensions?"}
    H --> I
    I -->|Yes| E
    I -->|No| J["Use the one remaining<br/>directory's resource"]
```

假设一台设备使用语言环境 `fr-CA`、屏幕密度 `xhdpi` 和屏幕方向 `port`。对于 `R.string.app_name`，系统可能包含：

```
values/strings.xml            (default)
values-fr/strings.xml         (French)
values-fr-rCA/strings.xml     (French Canada)
values-en/strings.xml         (English)
```

算法如下：

1. 排除 `values-en/`（语言错误）
2. 在剩余的选项中：`values/`、`values-fr/`、`values-fr-rCA/`
3. `values-fr-rCA/` 精确匹配语言+区域，因此排除 `values/` 和 `values-fr/`
4. 结果：使用 `values-fr-rCA/strings.xml`

### 47.3.4 字符串资源与复数（String Resources and Plurals）

字符串资源是最常见的特定语言环境资源。Android 支持以下几种类型：

```xml
<!-- Simple string -->
<string name="hello">Hello</string>

<!-- String with format arguments -->
<string name="welcome">Welcome, %1$s! You have %2$d messages.</string>

<!-- Plurals (quantity strings) -->
<plurals name="messages">
    <item quantity="zero">No messages</item>
    <item quantity="one">%d message</item>
    <item quantity="two">%d messages</item>   <!-- Arabic, Welsh, etc. -->
    <item quantity="few">%d messages</item>    <!-- Russian, Polish, etc. -->
    <item quantity="many">%d messages</item>   <!-- Arabic, etc. -->
    <item quantity="other">%d messages</item>  <!-- Fallback -->
</plurals>

<!-- String array -->
<string-array name="planets">
    <item>Mercury</item>
    <item>Venus</item>
    <item>Earth</item>
</string-array>
```

复数类别（`zero`、`one`、`two`、`few`、`many`、`other`）遵循 Unicode CLDR 复数规则。英语只使用 `one` 和 `other`。俄语使用 `one`、`few`、`many` 和 `other`。阿拉伯语则使用全部六个类别。

ICU 的 `PluralRules` 类可根据给定的数字和语言环境确定正确的类别：

```java
import android.icu.text.PluralRules;

PluralRules rules = PluralRules.forLocale(Locale.forLanguageTag("ar"));
String keyword = rules.select(3);  // "few" (Arabic: 3-10 are "few")
String keyword2 = rules.select(100); // "other"
```

### 47.3.5 翻译工作流（Translation Workflow）

AOSP 使用 XLIFF（XML 本地化交换文件格式，XML Localisation Interchange File Format）标准进行翻译。工作流如下：

```mermaid
flowchart LR
    A["Developer writes<br/>values/strings.xml"] --> B["Export to XLIFF"]
    B --> C["Translation Service<br/>(internal or external)"]
    C --> D["Import translated<br/>XLIFF files"]
    D --> E["Generate<br/>values-XX/strings.xml"]
    E --> F["Build into APK<br/>(AAPT2 compiles)"]
```

AAPT2（Android 资产打包工具，Android Asset Packaging Tool）将所有字符串资源编译为 `resources.arsc` 表中的二进制格式，并打包到 APK 中。在运行时，`ResourcesImpl` 从该表中读取数据，根据当前配置解析字符串资源。

### 47.3.6 用于测试的伪语言环境（Pseudo-Locales for Testing）

Android 提供了两个伪语言环境，帮助开发者在不等待翻译的情况下发现国际化（i18n）问题：

| 伪语言环境 | 标签 | 效果 |
|------------|------|------|
| 带重音的英语（Accented English） | `en-XA` | 添加重音符号，拉长文本（例如 "Hello" 变成 "[Heeelllloo]"） |
| 双向文本（Bidi (RTL)） | `ar-XB` | 镜像文本方向，包裹在 RTL 标记中 |

这些伪语言环境在开发者选项中启用，并在资源加载时对字符串进行转换。它们对于发现以下问题非常有用：

- 硬编码的字符串（未提取到资源中）
- 布局在文本变长时出现断裂
- RTL 布局问题
- 拼接字符串在其他词序下出错

---
## 47.4 右至左（RTL）支持

右至左（Right-to-left，RTL）文字——阿拉伯语、希伯来语、波斯语、乌尔都语等——要求整个用户界面镜像显示。文本从右向左流动，布局水平翻转，许多看似方向中立的元素（进度条、滑块、导航图标）也必须镜像。

### 47.4.1 布局方向

从 Android 4.2（API 17）起，视图系统支持两种布局方向：

```java
// View.java
public static final int LAYOUT_DIRECTION_LTR = 0;
public static final int LAYOUT_DIRECTION_RTL = 1;
public static final int LAYOUT_DIRECTION_INHERIT = 2;  // Inherit from parent
public static final int LAYOUT_DIRECTION_LOCALE = 3;   // Follow locale
```

方向在 XML 中设置：

```xml
<!-- In the manifest to enable RTL support globally -->
<application android:supportsRtl="true">

<!-- On individual views -->
<LinearLayout
    android:layoutDirection="locale"
    android:textDirection="locale"
    android:textAlignment="viewStart">
```

### 47.4.2 Start/End 与 Left/Right 的区别

RTL 支持的关键 API 变更在于用 `start`/`end` 替换了 `left`/`right`：

| 旧（仅 LTR） | 新（方向感知） | RTL 行为 |
|----------------|----------------------|-------------|
| `layout_marginLeft` | `layout_marginStart` | 映射到右边距 |
| `layout_marginRight` | `layout_marginEnd` | 映射到左边距 |
| `paddingLeft` | `paddingStart` | 映射到右内边距 |
| `paddingRight` | `paddingEnd` | 映射到左内边距 |
| `layout_alignParentLeft` | `layout_alignParentStart` | 右对齐 |
| `gravity="left"` | `gravity="start"` | 右对齐 |
| `drawableLeft` | `drawableStart` | 显示在右侧 |

视图系统在测量/布局时根据解析出的布局方向将 `start` 和 `end` 解析为物理的 `left` 和 `right`。

### 47.4.3 视图布局方向解析

布局方向解析遵循视图层级：

```mermaid
flowchart TD
    A["View.getLayoutDirection()"] --> B{"layoutDirection<br/>== INHERIT?"}
    B -->|No| C{"layoutDirection<br/>== LOCALE?"}
    C -->|Yes| D["Check TextUtils.getLayoutDirectionFromLocale()"]
    C -->|No| E["Return LTR or RTL directly"]
    B -->|Yes| F{Has parent?}
    F -->|Yes| G["Return parent.getLayoutDirection()"]
    F -->|No| H["Return Configuration.getLayoutDirection()"]
    D --> I["Check locale's script"]
    I --> J{"Script is RTL?<br/>(Arabic, Hebrew, ...)"}
    J -->|Yes| K["Return RTL"]
    J -->|No| L["Return LTR"]
```

**源码路径**：`frameworks/base/core/java/android/text/TextUtils.java`

`TextUtils.getLayoutDirectionFromLocale()` 方法询问 ICU 该区域设置（locale）是否为固有的 RTL。在 Android 17 中，该方法委托给 `ULocale.forLocale(locale).isRightToLeft()`，而不是直接检查文字的第一个码点，同时还支持开发者“强制 RTL”开关：

```java
// frameworks/base/core/java/android/text/TextUtils.java
public static int getLayoutDirectionFromLocale(Locale locale) {
    return ((locale != null && !locale.equals(Locale.ROOT)
                    && ULocale.forLocale(locale).isRightToLeft())
            // If forcing into RTL layout mode, return RTL as default
            || DisplayProperties.debug_force_rtl().orElse(false))
        ? View.LAYOUT_DIRECTION_RTL
        : View.LAYOUT_DIRECTION_LTR;
}
```

`ULocale.isRightToLeft()` 查询 ICU 的区域设置数据，因此诸如 `ar`（阿拉伯语）或 `he`（希伯来语）的区域设置即使没有文字子标签也会解析为 RTL，而塞尔维亚语（`sr`，无论用拉丁字母还是西里尔字母书写）则解析为 LTR，因为这两种文字都不是右至左文字。`DisplayProperties.debug_force_rtl()` 分支就是“强制 RTL 布局方向”开发者选项所切换的。

### 47.4.4 双向（Bidi）文本

RTL 支持中最复杂的方面是双向文本——同一段落内同时包含 RTL 和 LTR 文本片段。例如，包含英文产品名称的阿拉伯语句子，或带有数字的希伯来语段落。

Unicode 双向算法（UBA，UAX #9）定义了如何为显示重新排序字符。该算法：

1. 为每个字符分配双向类别（L、R、AL、EN、AN、ES、CS 等）
2. 解析显式嵌入层级（来自 LRE、RLE、LRO、RLO、PDF 标记以及 LRI、RLI、FSI、PDI 隔离）
3. 根据字符类别解析隐式层级
4. 根据解析出的层级重新排序字符以供显示

ICU 在 `external/icu/icu4c/source/common/ubidi.cpp` 中实现了 UBA。Minikin 通过其 `BidiUtils` 包装器使用该算法：

```cpp
// frameworks/minikin/libs/minikin/BidiUtils.cpp
// Uses ICU's ubidi.h for bidirectional analysis
```

```mermaid
graph LR
    subgraph "Logical Order (memory)"
        L1["A"] --> L2["B"] --> L3["C"]
        L3 --> L4["ג"] --> L5["ב"] --> L6["א"]
        L6 --> L7["1"] --> L8["2"]
    end

    subgraph "Visual Order (display, paragraph direction LTR)"
        V1["A B C"] --> V2["א ב ג"] --> V3["1 2"]
    end

    L1 -.->|"Level 0 (LTR)"| V1
    L4 -.->|"Level 1 (RTL, reordered)"| V2
    L7 -.->|"Level 0 (LTR)"| V3
```

### 47.4.5 RTL 镜像

许多 Unicode 字符在 RTL 上下文中有镜像副本。例如，括号 `(` 和 `)` 在 RTL 文本中会互换，以使视觉嵌套保持正确。ICU 提供了镜像信息：

```c
// Get the Bidi mirroring glyph
UChar32 mirrored = u_charMirror(0x0028); // '(' -> ')' in RTL context
```

除字符级镜像外，Android 的可绘制对象系统支持图标的自动镜像：

```xml
<!-- Drawable that auto-mirrors in RTL -->
<vector
    android:autoMirrored="true"
    android:width="24dp"
    android:height="24dp"
    ...>
```

导航图标（返回箭头、前进箭头）、进度指示器以及其他方向性元素应使用 `autoMirrored="true"`。

### 47.4.6 感知 RTL 的布局容器

当使用 `start`/`end` 属性时，标准布局容器会自动处理 RTL：

```java
// LinearLayout resolves gravity
// In RTL mode, Gravity.START resolves to Gravity.RIGHT
int resolvedGravity = Gravity.getAbsoluteGravity(gravity, layoutDirection);

// RelativeLayout resolves START_OF / END_OF
// In RTL mode, START_OF resolves to RIGHT_OF
```

`ConstraintLayout`、`RecyclerView` 和 `ViewPager2` 都支持 RTL。`ViewPager`（已弃用）不支持 RTL，这也是被 `ViewPager2` 替换的原因之一。

### 47.4.7 TextDirection 和 TextAlignment

除了布局方向外，Android 还提供了对文本方向和文本对齐的独立控制：

```xml
<!-- Text direction options -->
android:textDirection="firstStrong"   <!-- Default: first strong character determines direction -->
android:textDirection="anyRtl"        <!-- RTL if any RTL character is present -->
android:textDirection="ltr"           <!-- Force LTR -->
android:textDirection="rtl"           <!-- Force RTL -->
android:textDirection="locale"        <!-- Follow locale -->
android:textDirection="firstStrongLtr" <!-- First strong, default to LTR -->
android:textDirection="firstStrongRtl" <!-- First strong, default to RTL -->

<!-- Text alignment options -->
android:textAlignment="viewStart"   <!-- Align to start of view -->
android:textAlignment="viewEnd"     <!-- Align to end of view -->
android:textAlignment="textStart"   <!-- Align to start of text direction -->
android:textAlignment="textEnd"     <!-- Align to end of text direction -->
android:textAlignment="center"      <!-- Center -->
android:textAlignment="gravity"     <!-- Follow gravity -->
```

`viewStart` 和 `textStart` 之间的区别在于：当视图的布局方向与文本的固有方向不同时，例如，LTR 视图中的阿拉伯语文本，`viewStart` 在左侧，而 `textStart` 在右侧。

---
## 47.5 文本渲染管线

为全球文字正确渲染文本是 Android 中最复杂的子系统之一。它涉及四个主要组件协同工作：ICU（Unicode 算法）、HarfBuzz（文字整形）、Minikin（字体选择与布局）以及 FreeType/Skia（光栅化）。屏幕上出现的每个字符都经过了整个管线处理。

### 47.5.1 管线概览

```mermaid
flowchart TD
    A["Java: TextView.setText('Hello مرحبا')"] --> B["Framework: StaticLayout / BoringLayout"]
    B --> C["JNI: nComputeLayout()"]
    C --> D["Minikin: Layout::doLayout()"]

    D --> D1["1. BiDi Analysis<br/>(ICU ubidi)"]
    D1 --> D2["2. Script Itemization<br/>(ICU uscript)"]
    D2 --> D3["3. Font Itemization<br/>(Minikin FontCollection)"]
    D3 --> D4["4. Text Shaping<br/>(HarfBuzz hb_shape)"]
    D4 --> D5["5. Glyph Positioning<br/>(advance widths, kerning)"]

    D5 --> E["Return glyph IDs +<br/>positions to framework"]
    E --> F["Skia: drawTextBlob()"]
    F --> G["FreeType: Rasterize<br/>glyph outlines"]
    G --> H["GPU: Render to<br/>framebuffer"]

    style D fill:#e1f5fe
    style D1 fill:#fff3e0
    style D2 fill:#fff3e0
    style D3 fill:#fff3e0
    style D4 fill:#fff3e0
    style D5 fill:#fff3e0
```

### 47.5.2 第一步：双向（BiDi）分析

布局的第一步是双向分析。输入文本通过 Unicode 双向算法（经由 ICU 的 `ubidi.h`）进行分析，以确定每个字符的嵌入层级。

```cpp
// frameworks/minikin/libs/minikin/Layout.cpp
#include <unicode/ubidi.h>

// Layout.cpp uses BidiUtils to split text into runs of uniform direction
```

结果是**双向（bidi）运行**序列，每个序列具有统一的方向层级。例如，对于文本 "Hello مرحبا World"，结果可能为：

| 运行 | 文本 | 层级 | 方向 |
|------|------|------|------|
| 0 | "Hello " | 0 | LTR |
| 1 | "مرحبا" | 1 | RTL |
| 2 | " World" | 0 | LTR |

### 47.5.3 第二步：文字项分类

在每个双向运行内部，文本进一步按文字划分。ICU 的 `uscript_getScript()` 识别每个字符的文字。像 "Tokyo東京" 这样的混合文字文本会为拉丁文字和汉字文字生成独立的运行。

这一点很重要，因为不同的文字需要不同的整形引擎和字体文件。拉丁文字、CJK 文字、阿拉伯文字和天城文都使用不同的整形规则和不同的字体。

### 47.5.4 第三步：字体分类（Minikin）

对于每个文字运行，Minikin 的 `FontCollection` 选择最佳字体。这是 Minikin 的主要职责之一。

**源路径**：`frameworks/minikin/libs/minikin/FontCollection.cpp`

字体选择算法：

```mermaid
flowchart TD
    A["Input: code point +<br/>locale + style"] --> B["Check all font families<br/>in the collection"]
    B --> C["For each family:"]
    C --> D{"Does family's<br/>cmap cover this<br/>code point?"}
    D -->|No| E["Skip family"]
    D -->|Yes| F["Calculate match score"]
    F --> G["Score based on:<br/>1. Locale match<br/>2. Variant preference<br/>3. Style distance<br/>4. Family order"]
    G --> H["Best-scoring family wins"]
    H --> I["Return FakedFont<br/>(Font + fakery flags)"]
```

`FontCollection` 类维护一个按优先级排序的字体族列表。第一个覆盖给定码位的字体族获胜，但区域设置偏好可以覆盖此规则。例如，CJK 字符 U+8FD4 在日语（ja）、简体中文（zh-Hans）和繁体中文（zh-Hant）中具有不同的首选字形。Minikin 检查区域设置以选择正确的变体。

```cpp
// frameworks/minikin/include/minikin/FontCollection.h
class FontCollection {
public:
    static std::shared_ptr<FontCollection> create(
            const std::vector<std::shared_ptr<FontFamily>>& typefaces);

    // Key method: find the best font for a run of text
    FakedFont baseFontFaked(FontStyle style);
    // ...
};
```

`FakedFont` 结构体包含所选 `Font` 对象以及仿制标志，这些标志指示如果未找到确切的样式，字体引擎是否应合成粗体或斜体。

### 47.5.5 第四步：文字整形（HarfBuzz）

文字整形是将一串 Unicode 码位转换为一系列定位字形的过程。对于像拉丁文这样的简单文字，这主要是从字符到字形的 1:1 映射。对于复杂文字，整形涉及：

- **合字形成**："fi" → 一个单独的 "fi" 合字字形
- **上下文替换**：阿拉伯字母根据其位置（初始、中间、末尾、独立）改变形状
- **标记定位**：组合变音符号相对于其基字定位
- **重排序**：天城文和其他印度文字在整形期间重排字符（例如，天城文中的 "ki" 是辅音后键入元音，但显示为元音前辅音后）
- **簇形成**：多个码位形成一个视觉单元

HarfBuzz 是行业标准的开源文字整形引擎。它在 AOSP 中的位置为 `external/harfbuzz_ng/`。

**源路径**：`external/harfbuzz_ng/src/`

核心整形调用：

```c
// HarfBuzz shaping API (external/harfbuzz_ng/src/hb-buffer.h, hb-shape.h)
hb_buffer_t *buf = hb_buffer_create();
hb_buffer_add_utf16(buf, text, len, 0, len);
hb_buffer_set_direction(buf, HB_DIRECTION_RTL); // or HB_DIRECTION_LTR
hb_buffer_set_script(buf, HB_SCRIPT_ARABIC);
hb_buffer_set_language(buf, hb_language_from_string("ar", -1));

hb_shape(hb_font, buf, features, num_features);

// Extract results
unsigned int glyph_count;
hb_glyph_info_t *glyph_info = hb_buffer_get_glyph_infos(buf, &glyph_count);
hb_glyph_position_t *glyph_pos = hb_buffer_get_glyph_positions(buf, &glyph_count);
```

每个输出的字形都具有：

- **字形 ID**：字体字形表中的索引
- **簇（Cluster）**：该字形对应的输入字符
- **X 偏移 / Y 偏移**：绘制此字形后移动的距离
- **X 偏移量 / Y 偏移量**：绘制位置的调整（用于标记定位）

### 47.5.6 整形示例：阿拉伯文字

阿拉伯语是最复杂的整形文字之一。每个字母根据其在单词中的位置有最多四种形式：

| 字母 | 独立 | 初始 | 中间 | 末尾 |
|------|------|------|------|------|
| Ba (ب) | ﺏ | ﺑ | ﺒ | ﺐ |
| Seen (س) | ﺱ | ﺳ | ﺴ | ﺲ |
| Lam (ل) | ﻝ | ﻟ | ﻠ | ﻞ |

此外，阿拉伯语有强制性合字。最著名的是 Lam-Alef 合字：ل + ا = لا。HarfBuzz 读取字体的 OpenType 表（GSUB 用于字形替换，GPOS 用于字形定位）以应用所有这些规则。

```mermaid
flowchart LR
    subgraph "Input (logical order)"
        I1["ب"] --> I2["س"] --> I3["م"]
    end

    subgraph "After shaping"
        O1["ﺑ (initial)"] --> O2["ﺴ (medial)"] --> O3["ﻢ (final)"]
    end

    subgraph "After reordering (visual, RTL)"
        V3["ﻢ"] --> V2["ﺴ"] --> V1["ﺑ"]
    end
```

### 47.5.7 第五步：字形定位与布局

整形后，Minikin 累加字形位置以生成最终布局。`Layout` 类存储结果：

```cpp
// frameworks/minikin/include/minikin/Layout.h
struct LayoutGlyph {
    LayoutGlyph(FakedFont font, uint32_t glyph_id, uint32_t cluster,
                float x, float y)
            : font(font), glyph_id(glyph_id), cluster(cluster), x(x), y(y) {}
    FakedFont font;
    uint32_t glyph_id;
    uint32_t cluster;
    float x;
    float y;
};
```

布局还处理：

- **字符间距**：调整字符之间的空间。实现处理边界情况以避免在行首/行尾添加空间：

```cpp
// frameworks/minikin/libs/minikin/Layout.cpp
void adjustGlyphLetterSpacingEdge(const U16StringPiece& textBuf,
                                   const MinikinPaint& paint,
                                   RunFlag runFlag,
                                   std::vector<LayoutGlyph>* glyphs) {
    const float letterSpacing = paint.letterSpacing * paint.size * paint.scaleX;
    const float letterSpacingHalf = letterSpacing * 0.5f;
    // ... edge adjustments for LEFT_EDGE and RIGHT_EDGE ...
}
```

- **缓存**：Minikin 维护一个布局结果的 LRU 缓存，以避免重新整形相同的文本运行。缓存键包括文本、样式、区域设置和字体。

### 47.5.8 断行

Minikin 包含一个支持三种策略的复杂断行器：

```cpp
// frameworks/minikin/include/minikin/LineBreaker.h
enum class BreakStrategy : uint8_t {
    Greedy = 0,        // Fast, good-enough line breaking
    HighQuality = 1,   // Optimal (Knuth-Plass style) line breaking
    Balanced = 2,      // Minimize raggedness
};

enum class HyphenationFrequency : uint8_t {
    None = 0,          // Never hyphenate
    Normal = 1,        // Hyphenate when it improves layout
    Full = 2,          // Hyphenate aggressively
};
```

断行器实现：

```cpp
// frameworks/minikin/libs/minikin/LineBreaker.cpp
LineBreakResult breakIntoLines(const U16StringPiece& textBuffer,
                                BreakStrategy strategy,
                                HyphenationFrequency frequency,
                                bool justified,
                                const MeasuredText& measuredText,
                                const LineWidth& lineWidth,
                                const TabStops& tabStops,
                                bool useBoundsForWidth) {
    if (strategy == BreakStrategy::Greedy || textBuffer.hasChar(CHAR_TAB)) {
        return breakLineGreedy(textBuffer, measuredText, lineWidth, tabStops,
                               frequency != HyphenationFrequency::None,
                               useBoundsForWidth);
    } else {
        return breakLineOptimal(textBuffer, measuredText, lineWidth,
                                strategy, frequency, justified,
                                useBoundsForWidth);
    }
}
```

**贪心（Greedy）**策略在第一个适合行宽的机会处断开。**最优（Optimal）**策略（基于 TeX 的 Knuth-Plass 算法）全局考虑所有可能的断点，以最小化整个段落的视觉不一致性。**平衡（Balanced）**策略试图使所有行的宽度大致相同。

与断开策略正交的是，Minikin 还携带来自 CLDR 的断行**样式**和**单词样式**设置，通过 `android.graphics.text.LineBreakConfig` 向应用公开，并在 `frameworks/minikin/include/minikin/LineBreakStyle.h` 中本地定义：

```cpp
// frameworks/minikin/include/minikin/LineBreakStyle.h
enum class LineBreakStyle : uint8_t {
    None = 0, Loose = 1, Normal = 2, Strict = 3, NoBreak = 4, Auto = 5,
};
enum class LineBreakWordStyle : uint8_t {
    None = 0, Phrase = 1, Auto = 2,
};
```

这些映射到 Unicode 的 `lb` 和 `lw` 区域设置关键字（UTS #35）。`Strict`、`Normal` 和 `Loose` 控制 CJK 文本在小型假名和某些标点符号周围断开的激进程度，而 `LineBreakWordStyle::Phrase` 启用基于短语的断开，保持短日语和韩语短语完整而不在短语中断开。`Auto` 让 Minikin 根据区域设置和行数自行选择。

```mermaid
flowchart TD
    subgraph "Line Breaking Pipeline"
        A["Measured Text<br/>(glyphs + widths)"] --> B["Word Break<br/>Iterator (ICU)"]
        B --> C{Break Strategy?}
        C -->|Greedy| D["GreedyLineBreaker<br/>O(n) single pass"]
        C -->|HighQuality/Balanced| E["OptimalLineBreaker<br/>O(n^2) dynamic programming"]
        D --> F["Line break positions<br/>+ hyphenation edits"]
        E --> F
    end
```

### 47.5.9 断字

Minikin 包含一个断字引擎，使用来源于 TeX 断字模式的文件。`Hyphenator` 类加载特定语言的模式：

```cpp
// frameworks/minikin/include/minikin/Hyphenator.h
class Hyphenator {
    // ...
};

// frameworks/minikin/libs/minikin/HyphenatorMap.h
// Maps locales to their hyphenation patterns
```

断字模式文件安装在设备上的 `/system/usr/hyphen-data/hyph-*.hyb`。每个文件包含一种语言的编译模式。当单词不适合当前行且断字频率不为 `None` 时，断行器会咨询断字器。

### 47.5.10 光栅化：FreeType 和 Skia

Minikin 生成字形 ID 和位置后，实际渲染由 Skia（Android 的 2D 图形库）和 FreeType（字体光栅化器）处理。

**源路径**：`external/freetype/`（FreeType 库）

FreeType 的角色：

1. 解析字体文件（TrueType、OpenType、WOFF）
2. 从 `glyf` 或 `CFF` 表加载字形轮廓
3. 应用微调指令（如果存在）
4. 将轮廓光栅化为位图（或为 GPU 渲染提供轮廓）

```mermaid
flowchart LR
    A["Glyph ID"] --> B["FreeType: Load Outline<br/>from font file"]
    B --> C["Apply Hinting<br/>(if enabled)"]
    C --> D{Rendering mode}
    D -->|Software| E["Rasterize to<br/>grayscale bitmap"]
    D -->|GPU| F["Convert to<br/>path/distance field"]
    E --> G["Skia: Composite<br/>onto canvas"]
    F --> G
    G --> H["Final pixels<br/>on screen"]
```

Skia 位于框架和 FreeType/GPU 之间。它管理：

- 字形缓存（避免重新光栅化之前见过的字形）
- 亚像素定位（用于平滑文本滚动）
- 文本块构建（批量多个字形绘制以实现 GPU 效率）
- 彩色表情符号渲染（使用 CBDT/CBLC 或 COLRv1 字体表）

### 47.5.11 表情符号渲染

表情符号在文本渲染管线中是一个特殊情况。Android 使用 Noto Color Emoji 字体，其中包含彩色位图字形（CBDT/CBLC 格式）或矢量彩色字形（COLRv1）。

Minikin 的 `FontCollection` 对表情符号给予特殊处理：

```cpp
// frameworks/minikin/libs/minikin/FontCollection.cpp
const uint32_t EMOJI_STYLE_VS = 0xFE0F;  // Variation Selector 16 (emoji style)
const uint32_t TEXT_STYLE_VS = 0xFE0E;    // Variation Selector 15 (text style)
```

当字符后面跟着 VS16（U+FE0F）时，系统优先使用表情符号字体。当后面跟着 VS15（U+FE0E）时，优先使用文本样式字体。这样用户可以在同一基本码位上看到"心形表情符号"与"心形文本符号"。

表情符号序列（肤色修饰符、用于家庭/职业表情符号的 ZWJ 序列、由区域指示符对组成的国旗序列）全部通过整形管线处理：

```mermaid
flowchart LR
    A["👩 + ZWJ + 🚀"] --> B["HarfBuzz shapes<br/>the sequence"]
    B --> C{"Font has<br/>ligature?"}
    C -->|Yes| D["Single composite glyph<br/>'woman astronaut' 👩‍🚀"]
    C -->|No| E["Render individual<br/>emoji separately"]
```

Minikin 中的 `Emoji.cpp` 模块识别与表情符号相关的码位，并确保它们被路由到表情符号字体：

**源路径**：`frameworks/minikin/libs/minikin/Emoji.cpp`

---
## 47.6 字体系统

Android 的字体系统管理设备上安装的字体，将字体请求匹配到实际的字体文件，并支持可变字体，可在不同字重、字宽和其他轴之间进行插值。

### 47.6.1 系统字体配置

系统字体配置使用 XML 定义。历史上，`fonts.xml` 是主要的配置文件：

**源路径**：`frameworks/base/data/fonts/fonts.xml`

```xml
<!-- frameworks/base/data/fonts/fonts.xml (excerpt) -->
<familyset version="23">
    <!-- Default sans-serif font (Roboto) -->
    <family name="sans-serif">
        <font weight="100" style="normal">Roboto-Regular.ttf
          <axis tag="ital" stylevalue="0" />
          <axis tag="wdth" stylevalue="100" />
          <axis tag="wght" stylevalue="100" />
        </font>
        <font weight="400" style="normal">Roboto-Regular.ttf
          <axis tag="ital" stylevalue="0" />
          <axis tag="wdth" stylevalue="100" />
          <axis tag="wght" stylevalue="400" />
        </font>
        <font weight="700" style="normal">Roboto-Regular.ttf
          <axis tag="ital" stylevalue="0" />
          <axis tag="wdth" stylevalue="100" />
          <axis tag="wght" stylevalue="700" />
        </font>
        <!-- ... more weights and italic variants ... -->
    </family>
</familyset>
```

然而，当前 AOSP 源码中 `fonts.xml` 的注释表明了演变方向：

> 已弃用：此 XML 文件不再是系统中安装字体的来源。对于设备厂商：请将您的字体配置添加到 `platform/frameworks/base/data/font_fallback.xml`。

请注意，注释中指示厂商使用的 `font_fallback.xml` 实际上并不存在于代码树中；现代配置是三个 JSON 文件，与遗留的 `fonts.xml` 并存：

```
frameworks/base/data/fonts/
    fonts.xml              # Legacy (deprecated but maintained for compat)
    font_config.json       # Modern configuration
    fallback_order.json    # Fallback chain ordering
    alias.json             # Font family aliases
    fonts.mk               # Build rules for font installation
```

### 47.6.2 字体系列架构

Android 将字体组织成「系列（families）」。一个系列包含多个字体文件，它们在字重和样式（常规/斜体）上有所不同。系统根据请求的样式在系列内选择最佳匹配。

```mermaid
graph TD
    subgraph "Font Family: sans-serif (Roboto)"
        R100["Roboto Thin (100)"]
        R300["Roboto Light (300)"]
        R400["Roboto Regular (400)"]
        R500["Roboto Medium (500)"]
        R700["Roboto Bold (700)"]
        R900["Roboto Black (900)"]
        RI400["Roboto Italic (400i)"]
        RI700["Roboto Bold Italic (700i)"]
    end

    subgraph "Font Family: serif (Noto Serif)"
        NS400["Noto Serif Regular (400)"]
        NS700["Noto Serif Bold (700)"]
        NSI400["Noto Serif Italic (400i)"]
        NSI700["Noto Serif Bold Italic (700i)"]
    end

    subgraph "Font Family: monospace (Droid Sans Mono)"
        DSM["DroidSansMono (400)"]
    end

    REQUEST["Request: sans-serif, weight=700, italic"] --> R700
    REQUEST2["Request: serif, weight=400, normal"] --> NS400
```

### 47.6.3 后备链

当主要字体系列不包含某个字符的字形时，系统会遍历一条「后备链（fallback chain）」来查找包含该字形的字体。后备链的顺序经过安排，使得特定脚本的字体在通用字体之前被尝试：

```mermaid
flowchart TD
    A["Character: 日 (U+65E5)"] --> B{"sans-serif<br/>(Roboto)"}
    B -->|Not found| C{"Noto Sans CJK<br/>(locale-appropriate)"}
    C -->|Found!| D["Use Noto Sans CJK glyph"]

    A2["Character: ก (U+0E01, Thai)"] --> B2{"sans-serif<br/>(Roboto)"}
    B2 -->|Not found| C2{Noto Sans Thai}
    C2 -->|Found!| D2["Use Noto Sans Thai glyph"]

    A3["Character: A (U+0041)"] --> B3{"sans-serif<br/>(Roboto)"}
    B3 -->|Found!| D3["Use Roboto glyph"]
```

后备顺序是区域敏感的。对于设置为日语的设备，Noto Sans CJK 的日语变体会在中文变体之前被尝试。这确保了 CJK 语言之间共享的字符（汉字统一）使用适合区域的字形形式。

### 47.6.4 可变字体

现代 Android（API 26+）支持 OpenType 可变字体无需为每个字重提供单独的文件，可变字体包含一个单一的轮廓，可以沿一个或多个「轴（axes）」进行插值：

| 轴标签 | 名称 | 范围 | 示例 |
|--------|------|------|------|
| `wght` | 字重 | 1-1000 | 100=细体, 400=常规, 700=粗体 |
| `wdth` | 字宽 | 25-200 | 100=常规, 75=窄体, 125=宽体 |
| `ital` | 斜体 | 0-1 | 0=直立, 1=斜体 |
| `slnt` | 倾斜 | -90-90 | 倾斜角度（度） |
| `opsz` | 光学尺寸 | 变化 | 根据文本大小调整设计 |

在 `fonts.xml` 中，可变字体轴按条目指定：

```xml
<font weight="400" style="normal">Roboto-Regular.ttf
  <axis tag="ital" stylevalue="0" />
  <axis tag="wdth" stylevalue="100" />
  <axis tag="wght" stylevalue="400" />
</font>
```

Minikin 通过 `FontVariation` 和 `FVarTable` 类处理可变字体轴：

```cpp
// frameworks/minikin/include/minikin/FontVariation.h
// Represents a font variation axis setting (tag + value)

// frameworks/minikin/include/minikin/FVarTable.h
// Parses the 'fvar' table from OpenType font files
```

可变字体的优势非常显著：

- **更小的总文件大小**：一个可变字体替代 12-18 个静态文件
- **任意字重/字宽**：不限于预定义的 9 个字重值
- **平滑动画**：字重可以连续动画
- **光学尺寸调整**：文本在不同字号下自动调整设计细节

### 47.6.5 Typeface API

字体的 Java 端入口是 `Typeface` 类：

**源路径**：`frameworks/base/graphics/java/android/graphics/Typeface.java`

```java
// frameworks/base/graphics/java/android/graphics/Typeface.java
package android.graphics;

// Creating typefaces
Typeface roboto = Typeface.create("sans-serif", Typeface.NORMAL);
Typeface bold = Typeface.create(roboto, Typeface.BOLD);

// Custom typeface from font family
Typeface custom = new Typeface.Builder(assetManager, "fonts/MyFont.ttf")
    .setWeight(400)
    .setItalic(false)
    .build();

// Variable font with custom axis values
Typeface variable = new Typeface.Builder(assetManager, "fonts/Variable.ttf")
    .setFontVariationSettings("'wght' 600, 'wdth' 75")
    .build();
```

`Typeface` 封装了一个指向 Minikin `FontCollection` 的原生指针。当您调用 `Typeface.create("sans-serif", Typeface.BOLD)` 时，框架将：

1. 在系统字体配置中查找 "sans-serif" 的 `FontFamily`
2. 创建一个包含后备链中所有系列的 `FontCollection`
3. 将样式设置为粗体（字重 700，直立倾斜）
4. 返回一个封装了原生对象的 `Typeface`

### 47.6.6 字体提供者和可下载字体

Android 8.0（API 26）通过 `FontsContract` 和字体提供者引入了「可下载字体」。这允许应用在运行时从提供者（如 Google Fonts）请求字体：

```xml
<!-- In res/font/lobster.xml -->
<font-family xmlns:android="http://schemas.android.com/apk/res/android"
    android:fontProviderAuthority="com.google.android.gms.fonts"
    android:fontProviderPackage="com.google.android.gms"
    android:fontProviderQuery="Lobster"
    android:fontProviderCerts="@array/com_google_android_gms_fonts_certs">
</font-family>
```

字体提供者架构：

```mermaid
sequenceDiagram
    participant App as Application
    participant FContract as FontsContract
    participant Provider as Font Provider (e.g. GMS Fonts)
    participant Cache as Font Cache (/data/fonts/)

    App->>FContract: requestFont("Lobster")
    FContract->>Cache: Check local cache
    alt Font cached
        Cache-->>FContract: Return cached font
    else Font not cached
        FContract->>Provider: query() via ContentResolver
        Provider-->>FContract: Font file descriptor
        FContract->>Cache: Cache font locally
    end
    FContract-->>App: Typeface object
```

这避免了在每个 APK 中捆绑大型字体文件，并支持跨应用共享字体。

### 47.6.7 系统字体发现

应用可以使用 `SystemFonts` API（API 29+）枚举所有已安装的系统字体：

```java
import android.graphics.fonts.SystemFonts;

Set<Font> fonts = SystemFonts.getAvailableFonts();
for (Font font : fonts) {
    File file = font.getFile();           // /system/fonts/NotoSansCJK-Regular.ttc
    FontStyle style = font.getStyle();    // weight=400, slant=UPRIGHT
    String psName = font.getPostScriptName(); // "NotoSansCJK-Regular"
    int index = font.getTtcIndex();       // Index in TTC (TrueType Collection)
}
```

在原生端，Minikin 的 `SystemFonts` 类提供了相同的功能：

```cpp
// frameworks/minikin/include/minikin/SystemFonts.h
class SystemFonts {
public:
    static std::shared_ptr<FontCollection> findFontCollection(
            const std::string& familyName);

    static void registerFallback(const std::string& familyName,
                                 const std::shared_ptr<FontCollection>& fc);

    static void registerDefault(const std::shared_ptr<FontCollection>& fc);
    // ...
};
```

### 47.6.8 CJK 字体处理

中文、日文和韩文（CJK）字体是系统中最大的字体文件之一，因为它们包含数万个字形。AOSP 提供了 Noto Sans CJK 字体，覆盖了所有 CJK 统一表意文字。

由于 Unicode 中的汉字统一，相同的码点在不同的 CJK 区域中可能具有不同的首选字形形式：

| 码点 | 日语 | 简体中文 | 繁体中文 | 韩语 |
|------|------|---------|---------|------|
| U+9AA8（骨） | 骨（不同笔画） | 骨 | 骨 | 骨 |
| U+76F4（直） | 直（不同笔画） | 直 | 直 | 直 |

Minikin 通过区域感知的字体选择处理这个问题。字体配置定义了带有区域限制的 CJK 后备条目：

```xml
<!-- Noto Sans CJK JP (Japanese variant) -->
<family lang="ja">
    <font weight="400" style="normal">NotoSansCJK-Regular.ttc
        <axis tag="wght" stylevalue="400" />
    </font>
</family>

<!-- Noto Sans CJK SC (Simplified Chinese variant) -->
<family lang="zh-Hans">
    <font weight="400" style="normal">NotoSansCJK-Regular.ttc
        <axis tag="wght" stylevalue="400" />
    </font>
</family>
```

同一个物理文件（`NotoSansCJK-Regular.ttc`，一个 TrueType 集合）可以包含多个字体实例，每个实例都有针对特定区域定制的 CJK 字形。

### 47.6.9 字体文件格式

Android 支持多种字体文件格式：

| 格式 | 扩展名 | 描述 |
|------|--------|------|
| TrueType | `.ttf` | 单个字体，TrueType 轮廓 |
| OpenType | `.otf` | 单个字体，CFF 轮廓 |
| TrueType 集合 | `.ttc` | 一个文件中多个字体（CJK） |
| OpenType 集合 | `.otc` | 一个文件中多个字体（CFF） |
| 可变字体 | `.ttf`（带有 `fvar`） | 单个文件，多种样式 |

Minikin 的 `FontFileParser` 类解析字体文件头以提取元数据：

```cpp
// frameworks/minikin/include/minikin/FontFileParser.h
class FontFileParser {
    // Parses font tables: name, OS/2, fvar, cmap, etc.
};
```

`CmapCoverage` 类构建了一个紧凑的表示，表明字体覆盖了哪些 Unicode 码点：

```cpp
// frameworks/minikin/include/minikin/CmapCoverage.h
// Parses the 'cmap' table to build a SparseBitSet of covered code points
```

---
## 47.7 Android 17 中的国际化变更

Android 17 并未重新设计 i18n 技术栈；前文所述架构保持不变。变更的是底层的「数据和版本层」，以及一批已成熟或扩展的 locale 敏感 API。本节汇总了将文档或代码从早期版本迁移时需要注意的差异。

### 47.7.1 ICU 78 / Unicode 17.0 / CLDR 48.2

最显著的变更是 ICU 升级。Android 17 搭载 **ICU 78.3**（`external/icu/icu4c/source/common/unicode/uvernum.h`），它实现了 **Unicode 17.0**（`external/icu/icu4c/source/common/unicode/uchar.h`）并集成了 **CLDR 48.2** locale 数据集。捆绑的 `external/icu/icu4c/source/data/misc/icuver.txt` 记录了这两个版本戳（`CLDRVersion{"48"}`，`DataVersion{"78.3.0.0"}`）。在 16 到 17 版本的变更集中，这一集成表现为针对 ICU `maint-78` 的一系列 cherry-pick：

```text
ICU-23316 ICU 78.3 BRS Update version number to 78.3
ICU-23316 Integrate CLDR 48.2 (final) to ICU maint-78
ICU-23290 Integrate CLDR 48.1 final1 to ICU maint-78
```

实际影响波及上述所有层面：

| 层级 | 升级带来的变化 |
|-------|-----------------------|
| 字符属性（47.1.4） | 新的 Unicode 17.0 码点获得通用类别、文字和双向类别数据 |
| 排序（47.1.6） | 刷新后的 CLDR 排序定制；部分 locale 排序方式略有不同 |
| 断词迭代（47.1.7） | 更新了泰语、高棉语、老挝语、中日韩的字典/分段数据 |
| 格式化（47.1.8） | 来自 CLDR 48.2 的新增/变更的日期、数字和货币模式 |
| 复数（47.3.4） | 针对 CLDR 数据发生变化的 locale 进行复数规则细化 |

由于 ICU 位于 `com.android.i18n` APEX 中，整个数据集可以通过 Mainline 模块推送到设备，而无需完整系统镜像。

### 47.7.2 时区数据

ICU 和 `libcore` 所使用的时区数据库独立于 ICU 代码进行更新，位于 `system/timezone` 模块中。Android 17 的代码树携带 IANA **2025c** 版本，发行格式为 `010`（`system/timezone/output_data/version/tz_version`）。16 到 17 版本的变更集显示了数据的向前滚动（`Update Android TZDB from 2025a to 2025b`，然后到 2025c），发行格式增加到版本 `010`。与 ICU 一样，tzdata 通过 APEX 交付，因此夏令时和时区偏移修正无需系统更新即可到达设备。

### 47.7.3 现代 ICU API：MessageFormat 2.0 和分段

ICU 78 为 `android_icu4j` 带来了两个较新的 API 表面：

- **MessageFormat 2.0** 位于 `external/icu/android_icu4j/src/main/java/android/icu/message2/`（`MessageFormatter`、`MFParser`、`MFDataModel`，以及数字、日期和文本的函数工厂）。它是对经典 `MessageFormat` 的重新设计，在单个声明性消息字符串中处理语法一致、性别选择和嵌套格式化器。在 Android 上，它仍被标记为「技术预览」（`MessageFormatter.java` 中的每个公共入口点都使用 `@Deprecated` 注解，并带有「此 API 仅供技术预览使用」的说明），因此它仅供实验之用，而非稳定的应用 API。
- **现代分段 API** 位于 `external/icu/android_icu4j/src/main/java/android/icu/segmenter/`（`Segmenter`、`Segments`、`LocalizedSegmenter`、`RuleBasedSegmenter`）。它是 `BreakIterator` 的 Streams 风格替代方案，但在 Android 上被标记为 `@hide`（「草稿/临时/内部 API 在 Android 上隐藏」），因此应用继续使用 `BreakIterator`（47.1.7）进行词、行和句子边界划分。

要点：生产代码优先使用成熟的 `BreakIterator`、`NumberFormatter` 和 `DateFormat` API；将 `message2` 和 `segmenter` 视为追踪上游的预览版。

### 47.7.4 语法屈折与系统称谓

Android 在早期版本中引入了 `grammatical-gender` 配置维度和 `GrammaticalInflectionManager` API，以便应用选择阳性、阴性或中性措辞。语法性别值定义在 `Configuration` 上：

```java
// frameworks/base/core/java/android/content/res/Configuration.java
public static final int GRAMMATICAL_GENDER_NOT_SPECIFIED = 0;
public static final int GRAMMATICAL_GENDER_NEUTRAL       = 1;
public static final int GRAMMATICAL_GENDER_FEMININE      = 2;
public static final int GRAMMATICAL_GENDER_MASCULINE     = 3;
```

较新的内容是「系统级称谓」路径。在 `android.app.system_terms_of_address_enabled` 标志（`frameworks/base/core/java/android/app/grammatical_inflection_manager.aconfig`）背后，`GrammaticalInflectionManager` 增加了一个系统级语法性别，由用户一次性设置，应用读取该值，而无需各自单独提示：

```java
// frameworks/base/core/java/android/app/GrammaticalInflectionManager.java
@FlaggedApi(Flags.FLAG_SYSTEM_TERMS_OF_ADDRESS_ENABLED)
public int getSystemGrammaticalGender() { /* ... */ }

// @hide system API used by Settings to set the system-wide value
public void setSystemWideGrammaticalGender(int grammaticalGender) { /* ... */ }
```

`getSystemGrammaticalGender()` 是受标志保护的公共读取路径；对应的 `setSystemWideGrammaticalGender()` 是隐藏的系统 API，由设置应用用于记录用户的选择。服务端位于自己的包中：`frameworks/base/services/core/java/com/android/server/grammaticalinflection/`（`GrammaticalInflectionService`，以及备份、包监控和 shell 命令辅助程序，这些程序镜像了 47.2.3 中 `LocaleManagerService` 的布局）。每个应用的性别仍通过 `setRequestedApplicationGrammaticalGender()` 传递；当应用未设置自己的值时，系统值作为回退。

### 47.7.5 中日韩换行词组样式

47.5.8 中描述的基于短语的换行控制（`LineBreakStyle` / `LineBreakWordStyle` 位于 `frameworks/minikin/include/minikin/LineBreakStyle.h`，通过 `android.graphics.text.LineBreakConfig` 对应用可见）仍然是实现自然日语和韩语换行的推荐方式。`LINE_BREAK_WORD_STYLE_PHRASE` 将短短语保持在一起；`LINE_BREAK_STYLE_STRICT`/`NORMAL`/`LOOSE` 调节中日韩断行的宽松程度。随着 CLDR 48.2 的刷新，这些样式使用了更新的分段数据，因此现有代码无需更改，但生成的换行结果会遵循最新的 CLDR 约定。

---
## 47.8 动手实践

本节提供动手练习，以探索 Android 的国际化基础设施。

### 47.8.1 练习：检查设备上的 ICU 数据

连接到设备或模拟器，并检查 ICU 安装情况：

```bash
# Check the i18n APEX
adb shell pm list packages | grep i18n
# Should show: package:com.android.i18n

# Inspect ICU data location and read the major version off the filename
adb shell ls -la /apex/com.android.i18n/etc/icu/
# On Android 17: icudt78l.dat  (the "78" is the ICU major version)
```

### 47.8.2 练习：探索语言区域（Locale）设置

```bash
# List the device's supported locales
adb shell cmd locale_manager list-device-locales

# Get / set the system (device) locale
adb shell cmd locale_manager get-device-locale

# Set a per-app locale (requires adb root or appropriate shell permissions)
adb shell cmd locale_manager set-app-locales com.example.myapp --locales ja-JP

# Verify the per-app locale
adb shell cmd locale_manager get-app-locales com.example.myapp

# Inspect an app's resolved LocaleConfig (declared + any override)
adb shell cmd locale_manager get-app-localeconfig com.example.myapp
```

### 47.8.3 练习：启用伪语言区域（Pseudo-Locale）

1. 在设备上启用开发者选项
2. 导航至 **开发者选项 > 强制 RTL 布局方向**
   - 这会全局强制使用从右到左（RTL）布局，而无需更改语言
3. 导航至 **设置 > 系统 > 语言与输入 > 语言**
4. 添加 "English (XA)" 或 "Arabic (XB)" 作为主要语言
5. 观察文本是如何转换的：
   - `en-XA`：文本变为类似 "[Heeelllloo Wooorrrlllddd]" 的格式
   - `ar-XB`：文本反转并包裹在 RTL 标记中

### 47.8.4 练习：构建一个多语言区域应用

创建一个小型应用，展示语言区域感知行为：

```java
public class I18nDemoActivity extends Activity {
    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        setContentView(R.layout.activity_main);

        // Display current locale information
        LocaleList locales = getResources().getConfiguration().getLocales();
        StringBuilder sb = new StringBuilder();
        sb.append("Locale count: ").append(locales.size()).append("\n");
        for (int i = 0; i < locales.size(); i++) {
            Locale locale = locales.get(i);
            sb.append(String.format("  [%d] %s (%s)\n",
                i, locale.toLanguageTag(), locale.getDisplayName()));
        }

        // Show locale-aware formatting
        Locale primary = locales.get(0);
        sb.append("\nFormatted date: ")
          .append(DateFormat.getDateInstance(DateFormat.FULL, primary)
                  .format(new Date()));
        sb.append("\nFormatted number: ")
          .append(NumberFormat.getInstance(primary).format(1234567.89));

        // Show layout direction
        int layoutDir = getResources().getConfiguration().getLayoutDirection();
        sb.append("\nLayout direction: ")
          .append(layoutDir == View.LAYOUT_DIRECTION_RTL ? "RTL" : "LTR");

        ((TextView) findViewById(R.id.info)).setText(sb.toString());
    }
}
```

创建语言区域特定的字符串资源：

```xml
<!-- res/values/strings.xml -->
<resources>
    <string name="app_name">I18n Demo</string>
    <string name="greeting">Hello, World!</string>
    <plurals name="items">
        <item quantity="one">%d item</item>
        <item quantity="other">%d items</item>
    </plurals>
</resources>

<!-- res/values-fr/strings.xml -->
<resources>
    <string name="greeting">Bonjour le monde !</string>
    <plurals name="items">
        <item quantity="one">%d article</item>
        <item quantity="other">%d articles</item>
    </plurals>
</resources>

<!-- res/values-ar/strings.xml -->
<resources>
    <string name="greeting">!مرحبا بالعالم</string>
    <plurals name="items">
        <item quantity="zero">لا عناصر</item>
        <item quantity="one">عنصر %d</item>
        <item quantity="two">عنصران %d</item>
        <item quantity="few">%d عناصر</item>
        <item quantity="many">%d عنصرا</item>
        <item quantity="other">%d عنصر</item>
    </plurals>
</resources>

<!-- res/values-ja/strings.xml -->
<resources>
    <string name="greeting">こんにちは世界！</string>
    <plurals name="items">
        <item quantity="other">%d 件</item>
    </plurals>
</resources>
```

### 47.8.5 练习：使用布局检查器（Layout Inspector）检查文本渲染管线

1. 在设备或模拟器上启动你的应用
2. 打开 Android Studio 的布局检查器（Tools > Layout Inspector）
3. 选择一个显示混合方向文本的 `TextView`
4. 观察文本方向、对齐方式以及双向（bidi）属性
5. 使用 `adb shell dumpsys activity` 查看当前的 `Configuration`，包括语言区域和布局方向

### 47.8.6 练习：探索系统字体

```bash
# List all system fonts
adb shell ls /system/fonts/

# Check font configuration
adb shell cat /system/etc/fonts.xml | head -50

# Dump the resolved font configuration, families, and fallback chain
adb shell cmd font dump

# Show updatable-font module status (fonts shipped via the Fonts APEX)
adb shell cmd font status

# Check the Noto CJK font file
adb shell ls -la /system/fonts/NotoSansCJK*
```

### 47.8.7 练习：测试 RTL 布局

创建一个在从左到右（LTR）和从右到左（RTL）下都能正常工作的布局：

```xml
<?xml version="1.0" encoding="utf-8"?>
<LinearLayout
    xmlns:android="http://schemas.android.com/apk/res/android"
    android:layout_width="match_parent"
    android:layout_height="wrap_content"
    android:orientation="horizontal"
    android:padding="16dp">

    <!-- Icon on the START side (left in LTR, right in RTL) -->
    <ImageView
        android:layout_width="48dp"
        android:layout_height="48dp"
        android:layout_marginEnd="16dp"
        android:src="@drawable/ic_person"
        android:autoMirrored="true" />

    <!-- Text fills remaining space -->
    <LinearLayout
        android:layout_width="0dp"
        android:layout_height="wrap_content"
        android:layout_weight="1"
        android:orientation="vertical">

        <TextView
            android:layout_width="wrap_content"
            android:layout_height="wrap_content"
            android:text="@string/user_name"
            android:textDirection="firstStrong"
            android:textAlignment="viewStart" />

        <TextView
            android:layout_width="wrap_content"
            android:layout_height="wrap_content"
            android:text="@string/user_bio"
            android:textDirection="firstStrong"
            android:textAlignment="viewStart" />
    </LinearLayout>

    <!-- Action button on the END side -->
    <ImageButton
        android:layout_width="48dp"
        android:layout_height="48dp"
        android:layout_marginStart="16dp"
        android:src="@drawable/ic_arrow_forward"
        android:autoMirrored="true"
        android:contentDescription="@string/action_details" />
</LinearLayout>
```

通过以下方式进行测试：

1. 使用默认语言区域（LTR）运行
2. 切换至 RTL 语言区域（阿拉伯语或希伯来语）
3. 在开发者选项中启用「强制 RTL 布局方向」
4. 使用 `ar-XB` 伪语言区域

### 47.8.8 练习：直接使用 ICU4J

```java
import android.icu.text.BreakIterator;
import android.icu.text.Collator;
import android.icu.text.Normalizer2;
import android.icu.text.RuleBasedCollator;

// 1. Word breaking for Thai text
String thai = "สวัสดีครับ ยินดีต้อนรับ";
BreakIterator wordIter = BreakIterator.getWordInstance(
    new Locale("th"));
wordIter.setText(thai);
int start = wordIter.first();
for (int end = wordIter.next();
     end != BreakIterator.DONE;
     start = end, end = wordIter.next()) {
    Log.d("ICU", "Word: " + thai.substring(start, end));
}

// 2. Locale-aware sorting
List<String> names = Arrays.asList("Mueller", "Muller", "Moller");
Collator deCollator = Collator.getInstance(Locale.GERMAN);
names.sort(deCollator);
// German phonebook sort treats "Mueller" and "Muller" as equivalent

// 3. Unicode normalization
Normalizer2 nfc = Normalizer2.getNFCInstance();
String composed = nfc.normalize("a\u0308");  // a + combining umlaut -> a
Log.d("ICU", "NFC: " + composed + " (length=" + composed.length() + ")");
// Output: NFC: a (length=1)

// 4. Check if text is already normalized
boolean isNormalized = nfc.isNormalized("Cafe\u0301");  // false (not NFC)
String normalized = nfc.normalize("Cafe\u0301");         // "Cafe" (NFC)
```

### 47.8.9 练习：跟踪文本渲染管线

启用 systrace/perfetto 跟踪，观察文本渲染管线：

```bash
# Capture a trace with text rendering events
adb shell perfetto \
  -c - --txt \
  -o /data/misc/perfetto-traces/trace.pftrace \
  <<EOF
buffers: {
    size_kb: 63488
    fill_policy: DISCARD
}
data_sources: {
    config {
        name: "linux.ftrace"
        ftrace_config {
            ftrace_events: "sched/sched_switch"
            ftrace_events: "power/suspend_resume"
            atrace_categories: "view"
            atrace_categories: "gfx"
        }
    }
}
duration_ms: 10000
EOF

# Interact with the app (type text, scroll, etc.)
# Pull the trace file
adb pull /data/misc/perfetto-traces/trace.pftrace .
# Open in https://ui.perfetto.dev/
```

在跟踪结果中，查找：

- `TextView.onMeasure` 和 `TextView.onDraw` 切片
- `StaticLayout.generate` 用于文本布局计算
- Canvas 的 `drawTextBlob` 用于实际渲染

### 47.8.10 练习：构建自定义字体配置

对于设备厂商，创建一个自定义字体叠加层（overlay）：

```xml
<!-- vendor/my_device/overlay/fonts/fonts.xml -->
<familyset version="23">
    <!-- Override default sans-serif with a custom font -->
    <family name="sans-serif">
        <font weight="400" style="normal">MyCustomFont-Regular.ttf</font>
        <font weight="700" style="normal">MyCustomFont-Bold.ttf</font>
        <font weight="400" style="italic">MyCustomFont-Italic.ttf</font>
        <font weight="700" style="italic">MyCustomFont-BoldItalic.ttf</font>
    </family>

    <!-- Add a new named family -->
    <family name="my-brand-font">
        <font weight="400" style="normal">MyBrandFont-Regular.ttf</font>
    </family>
</familyset>
```

安装字体和配置文件：

```makefile
# In device.mk
PRODUCT_COPY_FILES += \
    vendor/my_device/fonts/MyCustomFont-Regular.ttf:system/fonts/MyCustomFont-Regular.ttf \
    vendor/my_device/fonts/MyCustomFont-Bold.ttf:system/fonts/MyCustomFont-Bold.ttf
```

---
## 总结

本章的核心要点：

1. **国际化组件（ICU）是基础**：几乎所有国际化（i18n）功能——字符属性、归一化、排序、断词迭代、格式化——都通过 ICU 实现，并且以 i18n APEX 模块的形式交付。

2. **语言区域管理是多层次的**：系统语言区域、应用语言区域以及配置传播协同工作，在整个平台内实现与语言区域适配的行为。

3. **资源限定符功能强大但需遵循规则**：资源选择的消除算法遵循严格的优先级，且语言区域位于优先级较高位置。

4. **从右到左（RTL）不仅是文本方向**：它需要镜像整个用户界面（UI），使用 `start`/`end` 替代 `left`/`right`，并通过 Unicode 双向算法（Unicode Bidirectional Algorithm）处理双向文本。

5. **文本渲染是一条深度流水线**：从 Unicode 码点到屏幕上的像素，文本需经过双向分析（bidi analysis）、文字项划分（script itemization）、字体选择（Minikin）、字形塑造（HarfBuzz）以及光栅化（FreeType/Skia）——每一步对全球文字的正确渲染都至关重要。

6. **字体系统感知语言区域**：中日韩（CJK）汉字统一、可变字体轴（variable font axes）、回退字体链（fallback chains）以及可下载字体共同确保了跨语言的正确且高效的文本显示。

7. **Android 17 推动了数据层而非架构的更新**：该技术栈升级至 ICU 78.3（Unicode 17.0、CLDR 48.2）以及 IANA 2025c 时区数据，两者均通过 APEX 交付；MessageFormat 2.0 和现代分段 API（modern segmentation API）作为预览功能引入；语法变形（grammatical inflection）新增了系统级“称谓”路径。现有的国际化代码继续可用，而格式化、排序和分段功能则跟随最新的 CLDR 惯例。

---
## 关键源文件参考

| 组件 | 源路径 |
|------|--------|
| ICU4C | `external/icu/icu4c/source/` |
| ICU4J (Android) | `external/icu/android_icu4j/` |
| ICU NDK library | `external/icu/libandroidicu/` |
| HarfBuzz | `external/harfbuzz_ng/src/` |
| FreeType | `external/freetype/` |
| Minikin | `frameworks/minikin/` |
| Minikin headers | `frameworks/minikin/include/minikin/` |
| Minikin source | `frameworks/minikin/libs/minikin/` |
| LocaleList | `frameworks/base/core/java/android/os/LocaleList.java` |
| LocaleManagerService | `frameworks/base/services/core/java/com/android/server/locales/LocaleManagerService.java` |
| TextUtils | `frameworks/base/core/java/android/text/TextUtils.java` |
| Typeface | `frameworks/base/graphics/java/android/graphics/Typeface.java` |
| ResourcesImpl | `frameworks/base/core/java/android/content/res/ResourcesImpl.java` |
| fonts.xml | `frameworks/base/data/fonts/fonts.xml` |
| Font data directory | `frameworks/base/data/fonts/` |
| ICU version constants | `external/icu/icu4c/source/common/unicode/uvernum.h` |
| Unicode version | `external/icu/icu4c/source/common/unicode/uchar.h` |
| MessageFormat 2.0 | `external/icu/android_icu4j/src/main/java/android/icu/message2/` |
| ICU segmentation API | `external/icu/android_icu4j/src/main/java/android/icu/segmenter/` |
| Time-zone data module | `system/timezone/` |
| Configuration (grammatical gender) | `frameworks/base/core/java/android/content/res/Configuration.java` |
| GrammaticalInflectionManager | `frameworks/base/core/java/android/app/GrammaticalInflectionManager.java` |
| GrammaticalInflectionService | `frameworks/base/services/core/java/com/android/server/grammaticalinflection/` |
| LineBreakConfig | `frameworks/base/graphics/java/android/graphics/text/LineBreakConfig.java` |
| LineBreakStyle (Minikin) | `frameworks/minikin/include/minikin/LineBreakStyle.h` |
| LocaleManager | `frameworks/base/core/java/android/app/LocaleManager.java` |
| LocaleConfig | `frameworks/base/core/java/android/app/LocaleConfig.java` |