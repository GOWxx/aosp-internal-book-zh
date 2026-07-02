# 第 21 章：Intent 系统深度剖析

Intent 系统是 Android 中核心的跨组件、跨应用消息传递机制。每一次 Activity 启动、每一次广播投递、每一次服务绑定、每一次内容提供者查询，最终都会通过一个 Intent 或类似 Intent 的机制流转。本章通过剖析实现它的真实 AOSP 源代码，深入拆解 Intent 的完整生命周期——从构造到解析再到投递。

---
## 21.1 意图（Intent）架构

### 21.1.1 Intent 对象模型

Intent 本质上是一个被动的数据结构——一个描述待执行操作的消息信封。该类定义在：

```
frameworks/base/core/java/android/content/Intent.java
```

源码中的 Javadoc 精准地描述了这一点：

> "An intent is an abstract description of an operation to be performed. It can be used
> with startActivity to launch an Activity, broadcastIntent to send it to any interested
> BroadcastReceiver components, and startService or bindService to communicate with a
> background Service."

Intent 类本身超过 13,000 行，包含数百个标准动作（action）常量、类别（category）常量、附加数据（extra）键定义和标记（flag）声明。然而，单个 Intent 实例实际携带的数据则放入一组精简的私有字段中（源码大约第 8129 行）：

```java
// frameworks/base/core/java/android/content/Intent.java, line ~8129
private String mAction;
private Uri mData;
private String mType;
private String mIdentifier;
private String mPackage;
private ComponentName mComponent;
private int mFlags;
private int mLocalFlags;
private int mExtendedFlags;
private ArraySet<String> mCategories;
private Bundle mExtras;
private Rect mSourceBounds;
private Intent mSelector;
private ClipData mClipData;
private int mContentUserHint = UserHandle.USER_CURRENT;
```

`mExtendedFlags` 字段（第 8138 行）是 Android 17 中意图重定向防御的载体；它保存了第 21.9.4 节中描述的 `EXTENDED_FLAG_*` 位。

这些字段按重要性分为两层。

**主字段**（用于解析和匹配）：

| 字段 | 类型 | 作用 |
|-------|------|---------|
| `mAction` | `String` | 要执行的通用动作（例如 `ACTION_VIEW`） |
| `mData` | `Uri` | 要操作的数据 URI |
| `mType` | `String` | 显式 MIME 类型 |
| `mComponent` | `ComponentName` | 显式目标组件 |
| `mCategories` | `ArraySet<String>` | 附加的分类类别 |
| `mPackage` | `String` | 将解析限制在特定包内 |
| `mIdentifier` | `String` | 用于区分其他内容相同的 Intent 的唯一标识 |

**辅助字段**（元数据和载荷）：

| 字段 | 类型 | 作用 |
|-------|------|---------|
| `mExtras` | `Bundle` | 任意键值对载荷数据 |
| `mFlags` | `int` | 行为标记（Activity 启动模式、BroadcastReceiver 标记） |
| `mSelector` | `Intent` | 用于解析的备用 Intent |
| `mClipData` | `ClipData` | 附加到 Intent 的富媒体内容 |
| `mSourceBounds` | `Rect` | 转场动画的视觉来源提示 |

### 21.1.2 Intent 结构图

```mermaid
classDiagram
    class Intent {
        -String mAction
        -Uri mData
        -String mType
        -String mIdentifier
        -String mPackage
        -ComponentName mComponent
        -int mFlags
        -int mLocalFlags
        -int mExtendedFlags
        -ArraySet~String~ mCategories
        -Bundle mExtras
        -Rect mSourceBounds
        -Intent mSelector
        -ClipData mClipData
        -int mContentUserHint
        +getAction() String
        +getData() Uri
        +getType() String
        +getComponent() ComponentName
        +getCategories() Set~String~
        +resolveType(ContentResolver) String
        +filterEquals(Intent) boolean
        +filterHashCode() int
        +setComponent(ComponentName) Intent
        +setAction(String) Intent
        +setData(Uri) Intent
        +setType(String) Intent
        +addCategory(String) Intent
        +putExtra(String, Object) Intent
        +setFlags(int) Intent
    }

    class IntentFilter {
        -int mPriority
        -int mOrder
        -ArraySet~String~ mActions
        -ArrayList~String~ mCategories
        -ArrayList~String~ mDataSchemes
        -ArrayList~PatternMatcher~ mDataSchemeSpecificParts
        -ArrayList~AuthorityEntry~ mDataAuthorities
        -ArrayList~PatternMatcher~ mDataPaths
        -ArrayList~String~ mDataTypes
        -int mVerifyState
        +matchAction(String) boolean
        +matchData(String, String, Uri) int
        +matchCategories(Set~String~) String
        +match(ContentResolver, Intent, boolean, String) int
        +addAction(String) void
        +addDataScheme(String) void
        +addDataAuthority(String, String) void
        +addDataPath(String, int) void
        +addDataType(String) void
        +addCategory(String) void
        +setPriority(int) void
    }

    class ResolveInfo {
        +ActivityInfo activityInfo
        +ServiceInfo serviceInfo
        +ProviderInfo providerInfo
        +IntentFilter filter
        +int priority
        +int preferredOrder
        +int match
        +UserHandle userHandle
        +boolean isInstantAppAvailable
    }

    class ComponentName {
        -String mPackage
        -String mClass
        +getPackageName() String
        +getClassName() String
        +flattenToString() String
    }

    Intent --> ComponentName : mComponent
    Intent --> Intent : mSelector
    IntentFilter --> "0..*" IntentFilter.AuthorityEntry : mDataAuthorities
    ResolveInfo --> IntentFilter : filter
    ResolveInfo --> ActivityInfo : activityInfo
    ResolveInfo --> ServiceInfo : serviceInfo
```

### 21.1.3 Intent 的两种形式

`Intent.java` 源码约第 257 行附近描述了两种基本形式：

**显式 Intent** 通过 `setComponent()` 或 `setClass()` 指定了目标组件。若设置了显式组件，系统将绕过所有解析逻辑——直接使用指定的组件。这是应用内导航和定位特定系统服务的机制。

**隐式 Intent** 未设置组件。它们携带了足够的信息（动作、数据、类型、类别），供系统确定哪个可用组件是最佳匹配。这是应用间通信以及利用 Intent 文档所述的“后期运行时绑定”的机制。

```mermaid
flowchart TD
    A[Intent Created] --> B{mComponent != null?}
    B -->|Yes| C[Explicit Intent]
    B -->|No| D[Implicit Intent]
    C --> E[Direct Component Delivery]
    D --> F[Intent Resolution]
    F --> G[PackageManager.queryIntentActivities]
    G --> H{Results count?}
    H -->|0| I[ActivityNotFoundException]
    H -->|1| J[Direct launch]
    H -->|>1| K[Chooser Dialog]
    E --> L[Component Receives Intent]
    J --> L
    K --> M[User Selects] --> L
```

### 21.1.4 filterEquals 契约

Intent 上有一个关键方法 `filterEquals()`，定义在约第 12088 行：

```java
// frameworks/base/core/java/android/content/Intent.java
public boolean filterEquals(Intent other) {
    if (other == null) {
        return false;
    }
    if (!Objects.equals(this.mAction, other.mAction)) return false;
    if (!Objects.equals(this.mData, other.mData)) return false;
    if (!Objects.equals(this.mType, other.mType)) return false;
    if (!Objects.equals(this.mIdentifier, other.mIdentifier)) return false;
    if (!Objects.equals(this.mPackage, other.mPackage)) return false;
    if (!Objects.equals(this.mComponent, other.mComponent)) return false;
    if (!Objects.equals(this.mCategories, other.mCategories)) return false;
    return true;
}
```

该方法定义了 Intent 在以下场景中的同一性：

- PendingIntent 匹配（两个具有 filterEquals 关系的 Intent 的 PendingIntent 共享相同的令牌）
- `FLAG_RECEIVER_REPLACE_PENDING` 广播替换
- 用作 HashMap 键的 `FilterComparison` 包装器

请注意，`mExtras` 被特意排除。两个仅附加数据不同的 Intent 在解析和 PendingIntent 场景中被视为相同的 Intent。这是常见的错误来源，PendingIntent 的 Javadoc 中有明确说明。

### 21.1.5 Intent 标记

Intent 类定义的标记分为两类，均编码为 `mFlags` 中的位掩码。

**Activity 标记**（大致在位 0-25）控制启动行为：

| 标记 | 值 | 效果 |
|------|--------|--------|
| `FLAG_ACTIVITY_NEW_TASK` | `0x10000000` | 启动到新任务（task）中 |
| `FLAG_ACTIVITY_CLEAR_TOP` | `0x04000000` | 清除栈中目标之上的 Activity |
| `FLAG_ACTIVITY_SINGLE_TOP` | `0x20000000` | 复用栈顶的现有实例 |
| `FLAG_ACTIVITY_NO_HISTORY` | `0x40000000` | 不保留在历史记录中 |
| `FLAG_ACTIVITY_CLEAR_TASK` | `0x00008000` | 启动前清空任务栈 |
| `FLAG_ACTIVITY_EXCLUDE_FROM_RECENTS` | `0x00800000` | 从最近任务（Recents）中隐藏 |
| `FLAG_ACTIVITY_FORWARD_RESULT` | `0x02000000` | 将结果转发给原始调用者 |
| `FLAG_ACTIVITY_LAUNCH_ADJACENT` | `0x00001000` | 多窗口并排启动 |

**BroadcastReceiver 标记**（大致在位 26-31）控制广播行为：

| 标记 | 值 | 效果 |
|------|--------|--------|
| `FLAG_RECEIVER_REGISTERED_ONLY` | `0x40000000` | 仅发送给已注册的接收器 |
| `FLAG_RECEIVER_REPLACE_PENDING` | `0x20000000` | 替换匹配的待发送广播 |
| `FLAG_RECEIVER_FOREGROUND` | `0x10000000` | 以前台优先级投递 |
| `FLAG_RECEIVER_NO_ABORT` | `0x08000000` | 有序广播不可中止 |
| `FLAG_RECEIVER_INCLUDE_BACKGROUND` | `0x01000000` | 包含已停止/后台应用 |
| `FLAG_RECEIVER_EXCLUDE_BACKGROUND` | `0x00800000` | 排除后台应用 |

**URI 权限标记**（位 0-2）授予临时访问权限：

| 标记 | 值 | 效果 |
|------|--------|--------|
| `FLAG_GRANT_READ_URI_PERMISSION` | `0x00000001` | 授予对数据 URI 的读权限 |
| `FLAG_GRANT_WRITE_URI_PERMISSION` | `0x00000002` | 授予对数据 URI 的写权限 |
| `FLAG_GRANT_PERSISTABLE_URI_PERMISSION` | `0x00000040` | 权限在重启后仍然存在 |
| `FLAG_GRANT_PREFIX_URI_PERMISSION` | `0x00000080` | 授予 URI 前缀权限 |

### 21.1.6 Intent 构造模式

Intent 类支持多种构造模式。理解这些模式至关重要，因为它们会影响哪些字段被填充以及解析行为。

**直接构造函数：**

```java
// Empty intent - requires setters
Intent intent = new Intent();

// Action-only intent
Intent intent = new Intent(Intent.ACTION_VIEW);

// Action + URI (implicit)
Intent intent = new Intent(Intent.ACTION_VIEW, Uri.parse("https://example.com"));

// Explicit class target
Intent intent = new Intent(context, TargetActivity.class);

// Explicit component via strings
Intent intent = new Intent();
intent.setClassName("com.example.app", "com.example.app.TargetActivity");
```

**setData/setType 的互斥性：**

一个关键的 API 微妙之处：`setData()` 会清除类型，而 `setType()` 会清除数据。要同时设置两者，必须使用 `setDataAndType()`：

```java
// WRONG: type is cleared
intent.setData(Uri.parse("content://media/images/1"));
intent.setType("image/jpeg");  // This clears mData!

// CORRECT: both preserved
intent.setDataAndType(Uri.parse("content://media/images/1"), "image/jpeg");
```

源码确认了这种互斥模式（`setData()` 在第 10488 行，`setType()` 在第 10545 行，`setDataAndType()` 在第 10605 行）：

```java
public @NonNull Intent setData(@Nullable Uri data) {
    mData = data;
    mType = null;   // Type cleared!
    return this;
}

public @NonNull Intent setType(@Nullable String type) {
    mData = null;   // Data cleared!
    mType = type;
    return this;
}

public @NonNull Intent setDataAndType(@Nullable Uri data, @Nullable String type) {
    mData = data;
    mType = type;   // Both preserved
    return this;
}
```

### 21.1.7 选择器（Selector）机制

`mSelector` 字段提供了一种强大但很少使用的间接机制。当设置了选择器时，系统会使用选择器 Intent 代替主 Intent 进行解析。但是，主 Intent 的同一性（用于 `filterEquals`）仍然基于主 Intent，而非选择器。

摘自源码（`setSelector()` 约第 10740 行）：

```java
// Intent.java
public void setSelector(@Nullable Intent selector) {
    if (selector == this) {
        throw new IllegalArgumentException(
                "Intent being set as a selector of itself");
    }
    if (selector != null && mPackage != null) {
        throw new IllegalArgumentException(
                "Can't set selector when package name is already set");
    }
    mSelector = selector;
}
```

用例：`CATEGORY_APP_BROWSER` 意图使用选择器来专门定位浏览器的启动器 Activity：

```java
Intent browserIntent = new Intent(Intent.ACTION_MAIN);
Intent selector = new Intent(Intent.ACTION_MAIN);
selector.addCategory(Intent.CATEGORY_APP_BROWSER);
browserIntent.setSelector(selector);
startActivity(browserIntent);
```

这会通过浏览器的 MAIN/LAUNCHER 入口点启动浏览器，而不是通过 VIEW 意图，从而避免了用户先前已正常启动浏览器时可能发生的任务栈混乱。

### 21.1.8 ClipData 与 URI 权限授予

`mClipData` 字段（第 8025 行）有双重用途：携带富媒体内容，并支持对多个 URI 授予 URI 权限。当设置了 `FLAG_GRANT_READ_URI_PERMISSION` 或 `FLAG_GRANT_WRITE_URI_PERMISSION` 时，授予的权限将同时应用于主 `mData` URI 和 ClipData 条目中的所有 URI。

摘自源码文档（约第 10633 行）：

> "The main feature of using this over the extras for data is that
> FLAG_GRANT_READ_URI_PERMISSION and FLAG_GRANT_WRITE_URI_PERMISSION will operate on
> any URI items included in the clip data."

这对于 `ACTION_SEND_MULTIPLE` 模式至关重要，应用会分享多个内容 URI：

```java
Intent shareIntent = new Intent(Intent.ACTION_SEND_MULTIPLE);
shareIntent.setType("image/*");
shareIntent.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION);

ArrayList<Uri> imageUris = new ArrayList<>();
imageUris.add(uri1);
imageUris.add(uri2);
imageUris.add(uri3);
shareIntent.putParcelableArrayListExtra(Intent.EXTRA_STREAM, imageUris);

// ClipData ensures URI permissions are granted for all URIs
ClipData clip = ClipData.newUri(resolver, "images", uri1);
for (int i = 1; i < imageUris.size(); i++) {
    clip.addItem(new ClipData.Item(imageUris.get(i)));
}
shareIntent.setClipData(clip);
```

### 21.1.9 Intent 的拷贝模式

Intent 类定义了三种拷贝模式（约第 8152 行）：

```java
private static final int COPY_MODE_ALL = 0;      // Full copy
private static final int COPY_MODE_FILTER = 1;    // Only filter-relevant fields
private static final int COPY_MODE_HISTORY = 2;   // All except extras/clipdata
```

`COPY_MODE_FILTER` 创建一个“剥离”的 Intent，仅包含用于匹配的字段：动作、数据、类型、标识符、包、组件和类别。标记、附加数据、ClipData 和源边界被排除。当系统需要存储一个 Intent 用于匹配目的而不需要载荷开销时，会使用该模式。

`COPY_MODE_HISTORY` 类似于完整拷贝，但如果附加数据非空，则会将其替换为 `Bundle.STRIPPED` 哨兵值。这用于历史记录和调试转储，无需完整的附加数据。

### 21.1.10 标准动作深入解析

Intent 类定义了超过 100 个标准动作。它们按目的分组：

**Activity 动作**（通过 `startActivity()` 启动）：

| 动作 | 字符串值 | 用途 |
|--------|-------------|---------|
| `ACTION_MAIN` | `android.intent.action.MAIN` | 主入口点 |
| `ACTION_VIEW` | `android.intent.action.VIEW` | 显示数据 |
| `ACTION_EDIT` | `android.intent.action.EDIT` | 编辑数据 |
| `ACTION_PICK` | `android.intent.action.PICK` | 选择一个项目 |
| `ACTION_CHOOSER` | `android.intent.action.CHOOSER` | 显示选择器对话框 |
| `ACTION_GET_CONTENT` | `android.intent.action.GET_CONTENT` | 按类型获取内容 |
| `ACTION_SEND` | `android.intent.action.SEND` | 分享内容 |
| `ACTION_SENDTO` | `android.intent.action.SENDTO` | 发送给特定收件人 |
| `ACTION_DIAL` | `android.intent.action.DIAL` | 显示拨号器 |
| `ACTION_CALL` | `android.intent.action.CALL` | 拨打电话 |
| `ACTION_INSERT` | `android.intent.action.INSERT` | 插入新数据 |
| `ACTION_DELETE` | `android.intent.action.DELETE` | 删除数据 |
| `ACTION_SEARCH` | `android.intent.action.SEARCH` | 执行搜索 |
| `ACTION_WEB_SEARCH` | `android.intent.action.WEB_SEARCH` | 网页搜索 |
| `ACTION_QUICK_VIEW` | `android.intent.action.QUICK_VIEW` | 预览数据 |
| `ACTION_INSERT_OR_EDIT` | `android.intent.action.INSERT_OR_EDIT` | 插入或编辑 |

**广播动作**（通过 `sendBroadcast()` 投递）：

| 动作 | 字符串值 | 受保护？ |
|--------|-------------|-----------|
| `ACTION_BOOT_COMPLETED` | `android.intent.action.BOOT_COMPLETED` | 是 |
| `ACTION_SHUTDOWN` | `android.intent.action.ACTION_SHUTDOWN` | 是 |
| `ACTION_TIME_TICK` | `android.intent.action.TIME_TICK` | 是 |
| `ACTION_TIME_CHANGED` | `android.intent.action.TIME_SET` | 是 |
| `ACTION_TIMEZONE_CHANGED` | `android.intent.action.TIMEZONE_CHANGED` | 是 |
| `ACTION_BATTERY_CHANGED` | `android.intent.action.BATTERY_CHANGED` | 是 |
| `ACTION_POWER_CONNECTED` | `android.intent.action.ACTION_POWER_CONNECTED` | 是 |
| `ACTION_PACKAGE_ADDED` | `android.intent.action.PACKAGE_ADDED` | 是 |
| `ACTION_PACKAGE_REMOVED` | `android.intent.action.PACKAGE_REMOVED` | 是 |
| `ACTION_SCREEN_ON` | `android.intent.action.SCREEN_ON` | 是 |
| `ACTION_SCREEN_OFF` | `android.intent.action.SCREEN_OFF` | 是 |
| `ACTION_LOCALE_CHANGED` | `android.intent.action.LOCALE_CHANGED` | 是 |

**标准类别：**

| 类别 | 字符串值 | 用途 |
|----------|-------------|---------|
| `CATEGORY_DEFAULT` | `android.intent.category.DEFAULT` | startActivity 的默认值 |
| `CATEGORY_BROWSABLE` | `android.intent.category.BROWSABLE` | 可从浏览器中打开 |
| `CATEGORY_LAUNCHER` | `android.intent.category.LAUNCHER` | 在应用启动器中显示 |
| `CATEGORY_HOME` | `android.intent.category.HOME` | 主屏幕替换 |
| `CATEGORY_ALTERNATIVE` | `android.intent.category.ALTERNATIVE` | 替代操作 |
| `CATEGORY_TAB` | `android.intent.category.TAB` | 标签页界面 |
| `CATEGORY_INFO` | `android.intent.category.INFO` | 包相关信息 |
| `CATEGORY_PREFERENCE` | `android.intent.category.PREFERENCE` | 偏好设置界面 |
| `CATEGORY_CAR_DOCK` | `android.intent.category.CAR_DOCK` | 车载底座 Activity |
| `CATEGORY_DESK_DOCK` | `android.intent.category.DESK_DOCK` | 桌面底座 Activity |
| `CATEGORY_APP_BROWSER` | `android.intent.category.APP_BROWSER` | 浏览器应用 |
| `CATEGORY_APP_EMAIL` | `android.intent.category.APP_EMAIL` | 电子邮件应用 |
| `CATEGORY_APP_MAPS` | `android.intent.category.APP_MAPS` | 地图应用 |
| `CATEGORY_APP_MESSAGING` | `android.intent.category.APP_MESSAGING` | 消息应用 |
| `CATEGORY_APP_MUSIC` | `android.intent.category.APP_MUSIC` | 音乐应用 |
| `CATEGORY_APP_CALENDAR` | `android.intent.category.APP_CALENDAR` | 日历应用 |
| `CATEGORY_APP_CONTACTS` | `android.intent.category.APP_CONTACTS` | 联系人应用 |
| `CATEGORY_APP_GALLERY` | `android.intent.category.APP_GALLERY` | 图库应用 |

---
## 21.2 Intent 解析

Intent 解析是将隐式 Intent 映射到一个或多个能够处理它的具体组件的过程。系统通过将 Intent 的属性与已安装软件包中的 `<intent-filter>` 声明以及动态注册的接收器进行比对来完成此解析。

### 21.2.1 解析架构

解析机制位于 PackageManagerService 及其辅助类中：

```
frameworks/base/services/core/java/com/android/server/pm/resolution/ComponentResolverBase.java
frameworks/base/services/core/java/com/android/server/pm/resolution/ComponentResolver.java
frameworks/base/services/core/java/com/android/server/pm/resolution/ComponentResolverApi.java
```

`ComponentResolverBase` 维护着四种专用的解析器，每种组件类型一个：

```java
// frameworks/base/services/core/java/com/android/server/pm/resolution/ComponentResolverBase.java
protected ComponentResolver.ActivityIntentResolver mActivities;
protected ComponentResolver.ProviderIntentResolver mProviders;
protected ComponentResolver.ReceiverIntentResolver mReceivers;
protected ComponentResolver.ServiceIntentResolver mServices;
protected ArrayMap<String, ParsedProvider> mProvidersByAuthority;
```

每个解析器都会为该类型的所有已安装组件的 IntentFilter 建立索引。当有解析查询到达时，相应的解析器会执行匹配。

```mermaid
flowchart TD
    A[Application calls startActivity/sendBroadcast/bindService] --> B[ActivityManagerService / PackageManagerService]
    B --> C{Intent has Component?}
    C -->|Yes: Explicit| D[Direct lookup by ComponentName]
    C -->|No: Implicit| E[ComponentResolverBase]
    E --> F{Target type?}
    F -->|Activity| G[ActivityIntentResolver.queryIntent]
    F -->|Receiver| H[ReceiverIntentResolver.queryIntent]
    F -->|Service| I[ServiceIntentResolver.queryIntent]
    F -->|Provider| J[ProviderIntentResolver.queryIntent]
    G --> K[Match against all registered IntentFilters]
    H --> K
    I --> K
    J --> K
    K --> L[Build List of ResolveInfo]
    L --> M[Apply filtering: permissions, visibility, user state]
    M --> N[Sort by priority, preferredOrder, match quality]
    N --> O[Return results]
    D --> O
```

### 21.2.2 显式 Intent 解析

显式解析很简单。当 Intent 上设置了 `mComponent` 时，系统会执行直接查找：

```java
// ComponentResolverBase.java
public boolean componentExists(@NonNull ComponentName componentName) {
    ParsedMainComponent component = mActivities.mActivities.get(componentName);
    if (component != null) return true;
    component = mReceivers.mActivities.get(componentName);
    if (component != null) return true;
    component = mServices.mServices.get(componentName);
    if (component != null) return true;
    return mProviders.mProviders.get(componentName) != null;
}
```

这是一个 O(1) 的 HashMap 查找，不涉及过滤匹配。组件必须存在、已启用、已对外暴露（或与调用方共享同一 UID），并且调用方必须具备任何必需的权限。

### 21.2.3 隐式 Intent 解析：三项测试

隐式解析会将 Intent 与相关组件类型注册的每一个 IntentFilter 进行匹配。`IntentFilter` 中的匹配算法（定义于 `frameworks/base/core/java/android/content/IntentFilter.java`）会依次进行三项测试。所有三项测试都必须通过才算匹配。

```mermaid
flowchart TD
    A[IntentFilter.match] --> B[Test 1: Action Match]
    B -->|Fail| C[NO_MATCH_ACTION: -3]
    B -->|Pass| D[Test 2: Data Match]
    D -->|Fail type| E[NO_MATCH_TYPE: -1]
    D -->|Fail data| F[NO_MATCH_DATA: -2]
    D -->|Pass| G[Test 3: Category Match]
    G -->|Fail| H[NO_MATCH_CATEGORY: -4]
    G -->|Pass| I[Match Success]
    I --> J[Return MATCH_CATEGORY_xxx + MATCH_ADJUSTMENT_NORMAL]
```

**测试一：Action 匹配** (`matchAction()`)：

Intent 的 action 必须出现在过滤器的 action 集合中。如果过滤器未指定任何 action，匹配必定失败。若 Intent 的 action 为 null，较新的 Android（面向 V+ 版本）会通过 `BLOCK_NULL_ACTION_INTENTS` 兼容性更改（变更 ID `293560872`，在 `IntentFilter.java` 第 202 行声明）阻止匹配。应用此逻辑的服务端钩子位于 `SaferIntentUtils`（第 21.10 节）中。

```java
// IntentFilter.java
public final boolean matchAction(String action) {
    return matchAction(action, false, null);
}

private boolean matchAction(String action, boolean wildcardSupported,
        @Nullable Collection<String> ignoreActions) {
    if (wildcardSupported && WILDCARD.equals(action)) {
        // Wildcard matches any action in the filter
        ...
        return !mActions.isEmpty();
    }
    if (ignoreActions != null && ignoreActions.contains(action)) {
        return false;
    }
    return hasAction(action);
}
```

**测试二：Data 匹配** (`matchData()`)：

数据匹配是最复杂的测试，它会根据过滤器的数据规范评估 Intent 的 MIME 类型、URI scheme、authority 以及 path。该方法返回一个匹配质量常量，用以编码匹配的具体程度：

| 常量 | 值 | 含义 |
|----------|-------|---------|
| `MATCH_CATEGORY_EMPTY` | `0x0100000` | 无数据规范 |
| `MATCH_CATEGORY_SCHEME` | `0x0200000` | Scheme 已匹配 |
| `MATCH_CATEGORY_HOST` | `0x0300000` | Scheme + host 已匹配 |
| `MATCH_CATEGORY_PORT` | `0x0400000` | Scheme + host + port 已匹配 |
| `MATCH_CATEGORY_PATH` | `0x0500000` | 完整 URI 已匹配 |
| `MATCH_CATEGORY_SCHEME_SPECIFIC_PART` | `0x0580000` | Scheme + SSP 已匹配 |
| `MATCH_CATEGORY_TYPE` | `0x0600000` | MIME 类型已匹配 |

更高的值表示更具体的匹配。`MATCH_ADJUSTMENT_NORMAL` 常量（`0x8000`）会作为质量基线添加到成功匹配的结果中。

来自 `IntentFilter.matchData()`（大约 1743 行的私有重载版本）的数据匹配逻辑遵循分层评估：

```mermaid
flowchart TD
    A[matchData: type, scheme, data] --> B{Filter has schemes?}
    B -->|No| C{scheme is content:/file:/empty?}
    C -->|No| D[NO_MATCH_DATA]
    C -->|Yes| E[Continue to type check]
    B -->|Yes| F{scheme in filter's schemes?}
    F -->|No| D
    F -->|Yes| G[MATCH_CATEGORY_SCHEME]
    G --> H{Filter has SSPs?}
    H -->|Yes| I{SSP matches?}
    I -->|Yes| J[MATCH_CATEGORY_SCHEME_SPECIFIC_PART]
    I -->|No| K[Try authority]
    H -->|No| K
    K --> L{Filter has authorities?}
    L -->|Yes| M{Authority matches?}
    M -->|No| D
    M -->|Yes| N{Filter has paths?}
    N -->|No| O[Use authority match level]
    N -->|Yes| P{Path matches?}
    P -->|No| D
    P -->|Yes| Q[MATCH_CATEGORY_PATH]
    L -->|No| R[Keep scheme match]
    E --> S{Filter has types?}
    J --> S
    O --> S
    Q --> S
    R --> S
    S -->|Yes| T{MIME type matches?}
    T -->|Yes| U[MATCH_CATEGORY_TYPE]
    T -->|No| V[NO_MATCH_TYPE]
    S -->|No| W{Intent has type?}
    W -->|Yes| V
    W -->|No| X[Return match + MATCH_ADJUSTMENT_NORMAL]
    U --> X
```

**测试三：Category 匹配** (`matchCategories()`)：

Intent 中的每一个 category 都必须出现在过滤器中。过滤器中多余、而 Intent 中没有的 category 不会导致失败。如果过滤器没有设置任何 category，则它只匹配不带 category 的 Intent。

```java
// IntentFilter.java, line ~1905
public final String matchCategories(Set<String> categories) {
    if (categories == null) {
        return null;  // Success: no categories required
    }
    Iterator<String> it = categories.iterator();
    if (mCategories == null) {
        return it.hasNext() ? it.next() : null;  // Fail if intent has categories
    }
    while (it.hasNext()) {
        final String category = it.next();
        if (!mCategories.contains(category)) {
            return category;  // Return the first unmatched category
        }
    }
    return null;  // Success: all categories matched
}
```

关键推论：任何希望通过 `startActivity()` 以隐式 Intent 触达的 Activity，都必须在其过滤器中声明 `CATEGORY_DEFAULT`，因为 `startActivity()` 总会向 Intent 中添加 `CATEGORY_DEFAULT`。

### 21.2.4 ResolveInfo：解析结果

解析的结果是一个 `ResolveInfo` 对象（或包含多个对象的列表），其定义位于：

```
frameworks/base/core/java/android/content/pm/ResolveInfo.java
```

关键字段：

```java
// ResolveInfo.java
public class ResolveInfo implements Parcelable {
    public ActivityInfo activityInfo;    // Non-null for activity/receiver matches
    public ServiceInfo serviceInfo;      // Non-null for service matches
    public ProviderInfo providerInfo;    // Non-null for provider matches
    public IntentFilter filter;          // The matched filter
    public int priority;                 // Declared priority
    public int preferredOrder;           // User preference order
    public int match;                    // Match quality constant
    public UserHandle userHandle;        // Cross-profile origin
    public boolean isInstantAppAvailable;
}
```

`match` 字段将匹配质量编码为 `MATCH_CATEGORY_MASK` 和 `MATCH_ADJUSTMENT_MASK` 的组合。当有多个组件匹配时，它们会按照以下规则排序：（1）priority（高的在前），（2）preferredOrder（用户偏好），（3）匹配质量（更具体的匹配在前）。

### 21.2.5 完整的 match() 方法

`IntentFilter` 中完整的 `match()` 方法（约 2453 行）统筹了上述三项测试以及较新的 extras 匹配：

```java
// IntentFilter.java, line ~2453
public final int match(String action, String type, String scheme,
        Uri data, Set<String> categories, String logTag, boolean supportWildcards,
        @Nullable Collection<String> ignoreActions, @Nullable Bundle extras) {
    // Test 1: Action
    if (action != null && !matchAction(action, supportWildcards, ignoreActions)) {
        return NO_MATCH_ACTION;
    }

    // Test 2: Data (type + scheme + authority + path)
    int dataMatch = matchData(type, scheme, data, supportWildcards);
    if (dataMatch < 0) {
        return dataMatch;
    }

    // Test 3: Categories
    String categoryMismatch = matchCategories(categories);
    if (categoryMismatch != null) {
        return NO_MATCH_CATEGORY;
    }

    // Test 4: Extras (newer addition, hidden API)
    String extraMismatch = matchExtras(extras);
    if (extraMismatch != null) {
        return NO_MATCH_EXTRAS;
    }

    return dataMatch;
}
```

请注意第四项测试：extras 匹配。尽管仍是一个隐藏 API，它允许系统服务创建能与特定 extra 值匹配的 IntentFilter。`matchExtras()` 方法（约 1942 行）会检查过滤器 extras 中的每一个键值对在 Intent 的 extras 中是否存在且值完全相同，若不匹配则返回 `NO_MATCH_EXTRAS` 哨兵值（`-5`，在 303 行定义）。

大多数客户端代码使用的便捷方法：

```java
// IntentFilter.java, line ~2387
public final int match(ContentResolver resolver, Intent intent,
        boolean resolve, String logTag) {
    String type = resolve ? intent.resolveType(resolver) : intent.getType();
    return match(intent.getAction(), type, intent.getScheme(),
                 intent.getData(), intent.getCategories(), logTag,
                 false /* supportWildcards */, null /* ignoreActions */,
                 intent.getExtras());
}
```

`resolve` 参数非常重要：当值为 true 时，会通过调用 `intent.resolveType(resolver)` 来确定类型，该方法会在未显式设置类型时向 ContentResolver 查询数据 URI 的 MIME 类型。当值为 false 时，则仅使用 `intent.getType()`（返回显式设置的类型或 null）。

### 21.2.6 Predicate API

IntentFilter 还提供了一个 `Predicate<Intent>` API，用于函数式风格的匹配：

```java
// IntentFilter.java, asPredicate()
public @NonNull Predicate<Intent> asPredicate() {
    return i -> match(null, i, false, TAG) >= 0;
}

public @NonNull Predicate<Intent> asPredicateWithTypeResolution(
        @NonNull ContentResolver resolver) {
    return i -> match(resolver, i, true, TAG) >= 0;
}
```

这使得如下用法成为可能：

```java
IntentFilter filter = new IntentFilter(Intent.ACTION_VIEW);
filter.addDataScheme("https");
filter.addDataAuthority("example.com", null);

List<Intent> matchingIntents = allIntents.stream()
    .filter(filter.asPredicate())
    .collect(Collectors.toList());
```

### 21.2.7 解析优先级与排序

当多个组件匹配一个隐式 Intent 时，系统必须选择使用哪一个（对于 Activity）或者确定投递顺序（对于广播）。排序算法会考虑以下几个因素：

```mermaid
flowchart TD
    A[Multiple matches found] --> B[Sort by priority descending]
    B --> C[Within same priority: sort by preferredOrder]
    C --> D[Within same preferredOrder: sort by match quality]
    D --> E[Within same match quality: sort by system vs third-party]
    E --> F{Single winner?}
    F -->|Yes| G[Launch directly]
    F -->|No| H{User has default set?}
    H -->|Yes| I[Launch default]
    H -->|No| J[Show chooser]
```

系统还会考虑：

- **默认浏览器**：在解析网页 URL 时，用户的默认浏览器会获得优先权
- **免安装应用**：如果 ResolveInfo 中的 `isInstantAppAvailable` 为 true，免安装应用版本可能会被优先选用
- **自动验证的域名**：经过域名验证的应用链接会完全绕过选择器（参见第 21.5 节）
- **跨资料匹配**：来自其他资料的匹配项会在选择器中显示，并带有工作/个人标记

### 21.2.8 CATEGORY_DEFAULT 深入探究

`CATEGORY_DEFAULT` 要求是 Intent 解析中最重要又最常被误解的方面之一。其确切行为如下：

1. `Context.startActivity()` 会自动向 Intent 添加 `CATEGORY_DEFAULT`
2. `PackageManager.queryIntentActivities()` 则**不会**自动添加
3. `Context.sendBroadcast()` 不会添加
4. `Context.startService()` 不会添加

这意味着：

- Activity 在通过隐式 intent 启动时**必须**声明 `CATEGORY_DEFAULT`
- 广播接收器**不需要** `CATEGORY_DEFAULT`
- 服务**不需要** `CATEGORY_DEFAULT`

```xml
<!-- This activity is reachable via startActivity() with implicit intent -->
<activity android:name=".ReachableActivity" android:exported="true">
    <intent-filter>
        <action android:name="com.example.MY_ACTION" />
        <category android:name="android.intent.category.DEFAULT" />
    </intent-filter>
</activity>

<!-- This activity is NOT reachable via startActivity() with implicit intent -->
<!-- But IS findable via queryIntentActivities() -->
<activity android:name=".HiddenActivity" android:exported="true">
    <intent-filter>
        <action android:name="com.example.MY_ACTION" />
        <!-- No CATEGORY_DEFAULT! -->
    </intent-filter>
</activity>
```

### 21.2.9 选择器

当多个 Activity 匹配一个隐式 Intent 且未设置默认值时，系统会显示一个选择器对话框。应用也可以显式调用选择器：

```java
Intent chooser = Intent.createChooser(targetIntent, "Share via");
startActivity(chooser);
```

`ACTION_CHOOSER` 会通过 `EXTRA_INTENT` 包装原始 intent，并可选择通过 `EXTRA_INITIAL_INTENTS` 添加附加选项。选择器本身是一个 Activity（`com.android.internal.app.ChooserActivity`），它会查询 PackageManager 并呈现结果。

```mermaid
sequenceDiagram
    participant App as Application
    participant ATMS as ActivityTaskManagerService
    participant AS as ActivityStarter
    participant ATS as ActivityTaskSupervisor
    participant PMS as PackageManagerService
    participant CR as ComponentResolver
    participant Chooser as ChooserActivity

    App->>ATMS: startActivity(implicit intent)
    ATMS->>AS: execute()
    AS->>ATS: resolveIntent()
    ATS->>PMS: PackageManagerInternal.resolveIntent()
    PMS->>CR: queryActivities(intent, resolvedType, flags, userId)
    CR-->>PMS: List<ResolveInfo>
    PMS-->>ATS: ResolveInfo (or multiple)
    ATS-->>AS: ResolveInfo
    alt Single match
        AS->>App: Launch matched activity
    else Multiple matches, no default
        AS->>Chooser: Launch with EXTRA_INTENT
        Chooser->>PMS: queryIntentActivities()
        PMS-->>Chooser: Full list
        Chooser->>App: User picks, launches selected
    end
```

### 21.2.10 基于 Scheme 匹配的细节

一个微妙但重要的行为：当过滤器未声明任何 scheme 时，它会隐式匹配没有数据 URI，或者带有 `content:` 或 `file:` scheme URI 的 intent。这允许仅基于 MIME 类型的过滤器与 ContentProvider 配合使用。来自 `matchData()` 方法的说明：

```java
// IntentFilter.java, line ~1802
} else {
    // Special case: match either an Intent with no data URI,
    // or with a scheme: URI.  This is to give a convenience for
    // the common case where you want to deal with data in a
    // content provider, which is done by type...
    if (scheme != null && !"".equals(scheme)
            && !"content".equals(scheme)
            && !"file".equals(scheme)) {
        return NO_MATCH_DATA;
    }
}
```

这意味着一个只包含 `<data android:mimeType="image/*"/>` 的过滤器将会匹配一个 `data=content://media/images/1` 且 `type=image/jpeg` 的 Intent，即使过滤器中未声明任何 scheme。

---
## 21.3 PendingIntent

PendingIntent 是一种令牌（token），代表一个未来要执行的 Intent 操作，由系统维护，任何持有该令牌的方都可以执行。它是 Android 框架中最关乎安全（security-sensitive）的对象之一。

### 21.3.1 源码位置与类结构

```
frameworks/base/core/java/android/app/PendingIntent.java
```

`PendingIntent` 类包装了一个 `IIntentSender` Binder 令牌：

```java
// PendingIntent.java, line ~135
public final class PendingIntent implements Parcelable {
    private final IIntentSender mTarget;
    private IBinder mWhitelistToken;
    private @Nullable PendingIntentInfo mCachedInfo;
}
```

实际的 PendingIntent 状态由服务端 `ActivityManagerService` 维护。客户端的 `PendingIntent` 对象仅仅是一个句柄（handle）。

### 21.3.2 创建方法

PendingIntent 通过四个静态工厂方法创建，分别对应四种操作类型：

```java
PendingIntent.getActivity(context, requestCode, intent, flags)
PendingIntent.getActivities(context, requestCode, intents, flags)
PendingIntent.getBroadcast(context, requestCode, intent, flags)
PendingIntent.getService(context, requestCode, intent, flags)
PendingIntent.getForegroundService(context, requestCode, intent, flags)
```

每个方法都会调用 `ActivityManagerService`，后者创建一个 `PendingIntentRecord` 并存储在与进程无关的映射中。`requestCode` 参数用于区分那些通过 `filterEquals()` 会被视作等价的 PendingIntent。

```mermaid
flowchart TD
    A[App calls PendingIntent.getActivity] --> B[checkPendingIntent: validate flags]
    B --> C[ActivityManager.getService.getIntentSender]
    C --> D[AMS.getIntentSenderLocked]
    D --> E{Existing PI with same filterEquals + requestCode?}
    E -->|Yes + FLAG_NO_CREATE| F[Return existing]
    E -->|Yes + FLAG_CANCEL_CURRENT| G[Cancel old, create new]
    E -->|Yes + FLAG_UPDATE_CURRENT| H[Update extras of existing]
    E -->|Yes + no special flag| I[Return existing as-is]
    E -->|No + FLAG_NO_CREATE| J[Return null]
    E -->|No| K[Create PendingIntentRecord]
    K --> L[Store in mIntentSenderRecords]
    L --> M[Return PendingIntent token]
    F --> M
    G --> M
    H --> M
```

### 21.3.3 PendingIntent 标志位

标志位既控制 PendingIntent 的行为，也影响其身份（identity）：

| Flag | Value | 行为 |
|------|-------|----------|
| `FLAG_ONE_SHOT` | `1<<30` | 只能发送一次；使用后自动取消 |
| `FLAG_NO_CREATE` | `1<<29` | 若无匹配的 PendingIntent 则返回 null |
| `FLAG_CANCEL_CURRENT` | `1<<28` | 先取消任何已有的匹配 PendingIntent |
| `FLAG_UPDATE_CURRENT` | `1<<27` | 替换现有匹配 PendingIntent 的 extras |
| `FLAG_IMMUTABLE` | `1<<26` | 禁止在发送时修改 |
| `FLAG_MUTABLE` | `1<<25` | 允许在发送时修改 |
| `FLAG_ALLOW_UNSAFE_IMPLICIT_INTENT` | `1<<24` | 允许 mutable + 隐式 Intent（危险） |

### 21.3.4 Mutable 与 Immutable PendingIntent

从 Android 12 (API 31) 开始，应用必须明确选择可变性（mutability）。兼容性变更 `PENDING_INTENT_EXPLICIT_MUTABILITY_REQUIRED`（变更 ID `160794467`）强制执行这一要求：

```java
// PendingIntent.java, line ~442
private static void checkPendingIntent(int flags, @NonNull Intent intent,
        @NonNull Context context, boolean isActivityResultType) {
    final boolean isFlagImmutableSet = (flags & PendingIntent.FLAG_IMMUTABLE) != 0;
    final boolean isFlagMutableSet = (flags & PendingIntent.FLAG_MUTABLE) != 0;

    if (isFlagImmutableSet && isFlagMutableSet) {
        throw new IllegalArgumentException(
            "Cannot set both FLAG_IMMUTABLE and FLAG_MUTABLE for PendingIntent");
    }

    if (Compatibility.isChangeEnabled(PENDING_INTENT_EXPLICIT_MUTABILITY_REQUIRED)
            && !isFlagImmutableSet && !isFlagMutableSet) {
        throw new IllegalArgumentException(
            packageName + ": Targeting S+ ... requires that one of "
            + "FLAG_IMMUTABLE or FLAG_MUTABLE be specified ...");
    }
}
```

从 Android 14 (API 34) 开始，通过 `BLOCK_MUTABLE_IMPLICIT_PENDING_INTENT`（变更 ID `236704164`）阻止使用隐式（implicit）Intent 创建 mutable PendingIntent：

```java
// PendingIntent.java, line ~481
public static boolean isNewMutableDisallowedImplicitPendingIntent(int flags,
        @NonNull Intent intent, boolean isActivityResultType) {
    if (isActivityResultType) return false;
    boolean isFlagMutableSet = (flags & PendingIntent.FLAG_MUTABLE) != 0;
    boolean isImplicit = (intent.getComponent() == null)
                      && (intent.getPackage() == null);
    boolean isFlagAllowUnsafe =
            (flags & PendingIntent.FLAG_ALLOW_UNSAFE_IMPLICIT_INTENT) != 0;
    return !isFlagNoCreateSet && isFlagMutableSet && isImplicit
            && !isFlagAllowUnsafe;
}
```

### 21.3.5 安全影响

PendingIntent 是一种委托（delegation）机制：它们以创建者的身份和权限执行，而不是发送者。这带来了几个安全考虑：

```mermaid
flowchart LR
    A[App A creates PendingIntent] -->|Carries A's identity| B[System stores PI record]
    B -->|Token passed to| C[App B receives PI token]
    C -->|Calls send| D[System executes with App A's identity]
    D --> E[Target component sees App A as caller]

    style A fill:#e1f5fe
    style C fill:#fff3e0
    style D fill:#ffebee
```

**框架强制执行的 security best practices：**

1. **默认使用 FLAG_IMMUTABLE** —— 防止发送者修改 Intent
2. **设置显式组件（explicit component）** —— 防止重定向攻击
3. **对敏感操作使用 FLAG_ONE_SHOT** —— 防止重放攻击
4. **避免 mutable + 隐式** —— 对 targetSdk 34+ 已阻止

### 21.3.6 getActivity 的实现路径

为 Activity 创建 PendingIntent 的实际过程沿着一个详细的系统路径进行。从 `PendingIntent.getActivityAsUser()`（约第 573 行）开始：

```java
// PendingIntent.java
public static PendingIntent getActivityAsUser(Context context, int requestCode,
        @NonNull Intent intent, int flags, Bundle options, UserHandle user) {
    String packageName = context.getPackageName();
    String resolvedType = intent.resolveTypeIfNeeded(context.getContentResolver());
    checkPendingIntent(flags, intent, context, false);
    try {
        intent.migrateExtraStreamToClipData(context);
        intent.prepareToLeaveProcess(context);
        IIntentSender target =
            ActivityManager.getService().getIntentSenderWithFeature(
                INTENT_SENDER_ACTIVITY, packageName,
                context.getAttributionTag(), null, null, requestCode,
                new Intent[] { intent },
                resolvedType != null ? new String[] { resolvedType } : null,
                flags, options, user.getIdentifier());
        return target != null ? new PendingIntent(target) : null;
    } catch (RemoteException e) {
        throw e.rethrowFromSystemServer();
    }
}
```

该路径的关键步骤：

1. **类型解析**：如果 Intent 含有 `content:` URI 但没有显式类型，`resolveTypeIfNeeded()` 将通过 ContentResolver 查询 MIME 类型
2. **验证**：`checkPendingIntent()` 强制执行可变性要求
3. **流迁移**：`migrateExtraStreamToClipData()` 将 EXTRA_STREAM URI 移至 ClipData，以便正确授予 URI 权限
4. **进程准备**：`prepareToLeaveProcess()` 在 Intent 跨越进程边界前对其进行安全检查
5. **IPC 调用**：请求通过 Binder 跨进程到达 `ActivityManagerService`

### 21.3.7 PendingIntent.send() 与 Fill-In

发送 PendingIntent 时，调用方可以额外传入一个填充（fill-in）Intent 来补充原始 Intent。填充只在 PendingIntent 为 mutable 时生效：

```java
pendingIntent.send(context, resultCode, fillInIntent);
```

填充过程使用 `Intent.fillIn()`，该方法遵循特定的填充标志：

```java
public static final int FILL_IN_ACTION       = 1<<0;
public static final int FILL_IN_DATA         = 1<<1;
public static final int FILL_IN_CATEGORIES   = 1<<2;
public static final int FILL_IN_COMPONENT    = 1<<3;
public static final int FILL_IN_PACKAGE      = 1<<4;
public static final int FILL_IN_SOURCE_BOUNDS = 1<<5;
public static final int FILL_IN_SELECTOR     = 1<<6;
public static final int FILL_IN_CLIP_DATA    = 1<<7;
```

默认情况下，填充 Intent 中的字段仅在原始 Intent 中对应字段为 null 或 empty 时才会替换。填充标志可以覆盖这一行为：例如，若设置了 `FILL_IN_ACTION`，即使原始 Intent 已有 action，也会总是被替换。

对于 immutable PendingIntent，填充 Intent 会被完全忽略。

### 21.3.8 OnFinished 回调

PendingIntent 通过 `OnFinished` 接口支持完成回调：

```java
// PendingIntent.java
public interface OnFinished {
    void onSendFinished(PendingIntent pendingIntent, Intent intent,
            int resultCode, String resultData, Bundle resultExtras);
}
```

这主要对广播 PendingIntent 有用，当你想知道有序广播的结果时。内部类 `FinishedDispatcher` 负责回调的分发，确保它在正确的 Handler 上运行。

### 21.3.9 PendingIntent 与通知

PendingIntent 是通知交互的骨干。每次通知点击、每个操作按钮和每个回复操作都使用 PendingIntent：

```mermaid
flowchart TD
    A[App creates notification] --> B[Create PendingIntent for content tap]
    A --> C[Create PendingIntent for action button 1]
    A --> D[Create PendingIntent for action button 2]
    A --> E[Create PendingIntent for inline reply]

    B --> F[Notification.Builder.setContentIntent PI]
    C --> G[Notification.Action uses PI]
    D --> H[Notification.Action uses PI]
    E --> I[RemoteInput attached to action PI]

    F --> J[NotificationManager.notify]
    G --> J
    H --> J
    I --> J

    J --> K[User taps notification]
    K --> L[System calls PendingIntent.send]
    L --> M[Action executes with creator's identity]
```

在通知中使用 FLAG_IMMUTABLE 的常见模式：

```java
// Content tap: immutable, explicit component
PendingIntent contentPI = PendingIntent.getActivity(context, 0,
    new Intent(context, DetailActivity.class).putExtra("id", itemId),
    PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT);

// Inline reply: must be mutable to receive RemoteInput
PendingIntent replyPI = PendingIntent.getBroadcast(context, 0,
    new Intent(context, ReplyReceiver.class),
    PendingIntent.FLAG_MUTABLE | PendingIntent.FLAG_UPDATE_CURRENT);
```

### 21.3.10 PendingIntent 的身份认定

两个 PendingIntent 在满足以下条件时被视为同一个：

- 相同的类型（activity、broadcast、service）
- 相同的请求码（requestCode）
- 相同的 Intent（根据 `filterEquals()`）
- 相同的标志位（包括可变性标志）

`FLAG_ONE_SHOT` 和 `FLAG_IMMUTABLE` 标志位也是身份的一部分。要检索之前创建的一次性 PendingIntent，必须同时传入 `FLAG_ONE_SHOT` 和 `FLAG_NO_CREATE`。

---
## 21.4 广播系统（Broadcast System）

广播系统将 Intent 传递给已注册的接收器。它是 Android 中最复杂的子系统之一，负责处理顺序、权限、后台限制、延迟投递和跨用户投递。

### 21.4.1 广播架构（Broadcast Architecture）

核心广播类位于：

```
frameworks/base/services/core/java/com/android/server/am/BroadcastQueue.java
frameworks/base/services/core/java/com/android/server/am/BroadcastRecord.java
frameworks/base/services/core/java/com/android/server/am/BroadcastProcessQueue.java
```

`BroadcastQueue` 是一个定义队列接口的抽象基类：

```java
// BroadcastQueue.java, line ~44
public abstract class BroadcastQueue {
    final @NonNull ActivityManagerService mService;
    final @NonNull Handler mHandler;
    final @NonNull BroadcastSkipPolicy mSkipPolicy;
    final @NonNull BroadcastHistory mHistory;
}
```

关键的抽象操作：

| 方法 | 用途 |
|--------|---------|
| `enqueueBroadcastLocked()` | 添加广播以备将来投递 |
| `finishReceiverLocked()` | 通知接收器完成 |
| `onApplicationAttachedLocked()` | 处理已附加的进程，派发待处理广播 |
| `onApplicationTimeoutLocked()` | 进程启动超时处理 |
| `onApplicationProblemLocked()` | 进程崩溃或 ANR（Application Not Responding）处理 |
| `onApplicationCleanupLocked()` | 进程被终止处理 |
| `isIdleLocked()` | 检查队列是否为空 |
| `waitForIdle()` | 阻塞直到所有广播被派发 |
| `waitForBarrier()` | 阻塞直到当前待处理广播派发完毕 |

### 21.4.2 BroadcastRecord：广播信封

传输中的每个广播都由 `BroadcastRecord` 表示：

```java
// BroadcastRecord.java, line ~82
final class BroadcastRecord extends Binder {
    final @NonNull Intent intent;           // the broadcast intent
    final @Nullable ComponentName targetComp;
    final @Nullable ProcessRecord callerApp;
    final @Nullable String callerPackage;
    final int callingPid;
    final int callingUid;
    final boolean ordered;                  // serialize delivery?
    final boolean sticky;                   // from sticky data?
    final boolean alarm;                    // from alarm trigger?
    final boolean pushMessage;              // from push message?
    final boolean interactive;              // from user interaction?
    final boolean initialSticky;            // initial sticky delivery?
    final boolean prioritized;              // multiple priority tranches?
    final boolean deferUntilActive;         // infinitely deferrable?
    final boolean urgent;                   // classified as urgent?
    final int userId;
    final @Nullable String[] requiredPermissions;
    final @Nullable String[] excludedPermissions;
    final @Nullable String[] excludedPackages;
    final @NonNull List<Object> receivers;  // BroadcastFilter and ResolveInfo
    final @DeliveryState int[] delivery;    // per-receiver delivery state
    final @NonNull String[] deliveryReasons;
    int nextReceiver;                       // index of next receiver
    int resultCode;
    @Nullable String resultData;
    @Nullable Bundle resultExtras;
    boolean resultAbort;
}
```

`receivers` 列表包含混合的对象：`BroadcastFilter`（用于动态注册的接收器）和 `ResolveInfo`（用于清单声明的接收器）。这些对象按优先级顺序交错排列。

### 21.4.3 投递状态机（Delivery State Machine）

`BroadcastRecord` 中的每个接收器都会经历一个投递状态机：

```java
// BroadcastRecord.java
static final int DELIVERY_PENDING   = 0;  // Waiting to run
static final int DELIVERY_DELIVERED = 1;  // Finished successfully (terminal)
static final int DELIVERY_SKIPPED   = 2;  // Skipped by policy (terminal)
static final int DELIVERY_TIMEOUT   = 3;  // Timed out (terminal)
static final int DELIVERY_SCHEDULED = 4;  // Currently executing
static final int DELIVERY_FAILURE   = 5;  // Dispatch failure (terminal)
static final int DELIVERY_DEFERRED  = 6;  // Deferred while app cached
```

```mermaid
stateDiagram-v2
    [*] --> PENDING
    PENDING --> SCHEDULED : Dispatched to process
    PENDING --> SKIPPED : Policy skip
    PENDING --> DEFERRED : App cached
    SCHEDULED --> DELIVERED : Receiver calls finish
    SCHEDULED --> TIMEOUT : ANR timeout
    SCHEDULED --> FAILURE : Process crashed
    DEFERRED --> PENDING : App un-cached
    DEFERRED --> SKIPPED : Cleanup
    DELIVERED --> [*]
    SKIPPED --> [*]
    TIMEOUT --> [*]
    FAILURE --> [*]
```

### 21.4.4 BroadcastProcessQueue

现代广播实现使用每个进程的队列：

```java
// BroadcastProcessQueue.java, line ~67
class BroadcastProcessQueue {
    final @NonNull BroadcastConstants constants;
    final @NonNull String processName;
    final int uid;
    @Nullable BroadcastProcessQueue processNameNext;  // linked list
    @Nullable BroadcastProcessQueue runnableAtNext;    // runnable list
    @Nullable BroadcastProcessQueue runnableAtPrev;
    @Nullable ProcessRecord app;
}
```

这种设计使得广播系统能够：

- 对每个进程的投递进行速率限制
- 延迟投递到已缓存/冻结的进程
- 在进程内保持顺序的同时允许跨进程并行
- 处理进程死亡时不会丢失其他进程的广播状态

```mermaid
flowchart TD
    A[sendBroadcast Intent] --> B[AMS.broadcastIntentLocked]
    B --> C[Resolve receivers: manifest + registered]
    C --> D[Create BroadcastRecord]
    D --> E[BroadcastQueue.enqueueBroadcastLocked]
    E --> F{For each receiver}
    F --> G[Find/Create BroadcastProcessQueue for target process]
    G --> H[Enqueue into per-process queue]
    H --> I{Process running?}
    I -->|Yes| J[Schedule delivery: DELIVERY_SCHEDULED]
    I -->|No| K{Manifest receiver?}
    K -->|Yes| L[Start process, then deliver]
    K -->|No| M[DELIVERY_SKIPPED: process not running]
    J --> N[IApplicationThread.scheduleReceiver]
    N --> O[Receiver.onReceive executes]
    O --> P[AMS.finishReceiver]
    P --> Q[DELIVERY_DELIVERED]
    L --> J
```

### 21.4.5 有序广播（Ordered Broadcasts）

有序广播按优先级顺序每次投递给一个接收器。每个接收器可以检查和修改结果，或者中止广播。

```java
// Sending an ordered broadcast
sendOrderedBroadcast(
    intent,
    receiverPermission,
    resultReceiver,     // final receiver (always called)
    scheduler,
    initialCode,
    initialData,
    initialExtras
);
```

在 `BroadcastRecord` 中，`ordered` 字段对于有序广播为 `true`。`resultCode`、`resultData` 和 `resultExtras` 字段携带滚动结果，每个接收器都可以修改。当接收器调用 `abortBroadcast()` 时，`resultAbort` 字段被设置。

```mermaid
sequenceDiagram
    participant S as Sender
    participant AMS as ActivityManagerService
    participant R1 as Receiver 1 (priority=100)
    participant R2 as Receiver 2 (priority=50)
    participant R3 as Receiver 3 (priority=0)
    participant FR as Final Receiver

    S->>AMS: sendOrderedBroadcast(intent, resultReceiver=FR)
    AMS->>R1: onReceive(intent)
    R1->>AMS: setResultData("modified by R1")
    AMS->>R2: onReceive(intent, resultData="modified by R1")
    R2->>AMS: abortBroadcast()
    Note over AMS,R3: R3 skipped due to abort
    AMS->>FR: onReceive(resultCode, resultData, resultExtras)
    Note over FR: Final receiver always called, even after abort
```

有序广播的关键行为：

- 接收器按最高优先级先后顺序执行
- 每个接收器有超时时间（前台通常为 10 秒）
- `abortBroadcast()` 停止向剩余的接收器投递
- 最终/结果接收器始终执行，无论是否中止
- `FLAG_RECEIVER_NO_ABORT` 阻止接收器中止广播

### 21.4.6 粘性广播（Sticky Broadcasts）

粘性广播在投递后仍然保留。当接收器为粘性动作注册时，它会立即收到具有该动作的最后一次广播。

```java
// Deprecated but still functional in the source:
sendStickyBroadcast(intent);
```

粘性广播在 API 21 中被弃用，其使用需要 `BROADCAST_STICKY` 权限。系统内部仍将它们用于某些系统状态，如 `ACTION_BATTERY_CHANGED`。

```mermaid
flowchart TD
    A[sendStickyBroadcast] --> B[AMS stores intent in sticky map]
    B --> C[Normal broadcast delivery to current receivers]
    C --> D[Intent persists in sticky map]
    D --> E[Later: registerReceiver with matching filter]
    E --> F[Immediately receive stored sticky intent]
    E --> G[Also receive future broadcasts normally]

    style D fill:#fff3e0
```

在 `BroadcastRecord` 中，粘性广播由布尔型字段 `sticky` 标识，从粘性存储的初始投递会将 `initialSticky` 设置为 `true`。

### 21.4.7 已注册接收器与清单接收器（Registered vs. Manifest Receivers）

Android 支持两种广播接收器注册机制：

**动态（已注册）接收器** 在运行时通过 `Context.registerReceiver()` 注册。它们仅在注册组件存活期间存在。在接收器列表中，它们表示为 `BroadcastFilter` 对象。

**静态（清单）接收器** 在 `AndroidManifest.xml` 中用 `<receiver>` 标签声明。即使应用未运行（受后台限制），它们也可以被启动。在接收器列表中，它们表示为 `ResolveInfo` 对象。

```mermaid
flowchart LR
    subgraph "Dynamic Registration"
        A1[Context.registerReceiver] --> B1[BroadcastFilter stored in AMS]
        B1 --> C1[Delivered to running process only]
    end

    subgraph "Manifest Registration"
        A2["&lt;receiver&gt; in AndroidManifest.xml"] --> B2[ResolveInfo from PackageManager]
        B2 --> C2[Can start process if needed]
    end

    C1 --> D[BroadcastRecord.receivers list]
    C2 --> D
```

**后台限制**（Android 8.0+）：大多数隐式广播无法投递到清单声明的接收器。目标 API 为 26+ 的应用只能在清单中接收一小部分豁免广播的白名单隐式广播。引入此限制是为了减少不必要的进程启动并延长电池续航。

清单接收器限制的例外包括：

- `ACTION_BOOT_COMPLETED`
- `ACTION_LOCALE_CHANGED`
- `ACTION_USB_ACCESSORY_ATTACHED`
- 具有显式组件目标（explicit component）的广播

### 21.4.8 LocalBroadcastManager

`LocalBroadcastManager`（在 AndroidX 库中，现已弃用）提供了进程内广播投递，无需 IPC（Inter-Process Communication）开销。它被实现为一个简单的观察者模式（observer pattern），不涉及 `ActivityManagerService`。

现代替代方案是使用 `LiveData`、`Flow` 或其他响应式模式进行进程内通信。系统从未在内部使用 `LocalBroadcastManager`。

### 21.4.9 广播投递优先级（Broadcast Delivery Prioritization）

现代队列系统中的广播携带分类元数据：

```java
// BroadcastRecord.java fields
final boolean alarm;              // BROADCAST_TYPE_ALARM
final boolean pushMessage;        // BROADCAST_TYPE_PUSH_MESSAGE
final boolean interactive;        // BROADCAST_TYPE_INTERACTIVE
final boolean urgent;             // classified as urgent
final boolean deferUntilActive;   // BROADCAST_TYPE_DEFERRABLE_UNTIL_ACTIVE
```

`BroadcastProcessQueue` 使用这些信息来确定投递的紧迫性和调度。交互式广播（由用户操作触发）优先于闹钟广播，闹钟广播优先于后台广播。

### 21.4.10 广播 ANR（Broadcast ANR）

当广播接收器未在其超时时间内完成时，系统触发 ANR（Application Not Responding）：

- 前台广播：10 秒
- 后台广播：60 秒

`BroadcastRecord` 中的 `receiverTime` 字段跟踪当前接收器开始执行的时间。`anrCount` 字段跟踪特定广播导致的 ANR 次数。

```mermaid
sequenceDiagram
    participant BQ as BroadcastQueue
    participant Proc as Target Process
    participant AMS as ActivityManagerService

    BQ->>Proc: scheduleReceiver(intent)
    Note over BQ: Start ANR timer (10s/60s)
    alt Normal completion
        Proc->>BQ: finishReceiver(resultCode)
        BQ->>BQ: Cancel ANR timer
    else Timeout
        BQ->>AMS: broadcastTimeoutLocked()
        AMS->>AMS: appNotResponding(process)
        Note over AMS: Show ANR dialog
    end
```

### 21.4.11 BroadcastOptions

`BroadcastOptions` 类提供了对广播投递的细粒度控制。它以 `Bundle` 的形式传递给 `sendBroadcast()`：

```java
BroadcastOptions options = BroadcastOptions.makeBasic();
options.setDeliveryGroupPolicy(BroadcastOptions.DELIVERY_GROUP_POLICY_MOST_RECENT);
options.setDeferralPolicy(BroadcastOptions.DEFERRAL_POLICY_UNTIL_ACTIVE);

sendBroadcast(intent, null, options.toBundle());
```

`BroadcastOptions` 中可用的关键选项：

| 选项 | 用途 |
|--------|---------|
| `setDeliveryGroupPolicy()` | 控制相似广播的分组 |
| `setDeferralPolicy()` | 何时延迟投递（例如，直到应用处于活跃状态） |
| `setTemporaryAppAllowlist()` | 授予临时后台执行白名单（allowlist） |
| `setRequireCompatChange()` | 仅投递给具有特定兼容性变更（compat change）的应用 |
| `setShareIdentityEnabled()` | 与接收器共享发送方身份 |

`DEFERRAL_POLICY_UNTIL_ACTIVE` 策略对于电池优化尤为重要。具有此策略的广播会被挂起，直到目标应用进入前台或以其他方式活跃。来自 `BroadcastRecord.java`：

```java
// BroadcastRecord.java
static boolean CORE_DEFER_UNTIL_ACTIVE = true;
```

启用后，使用 `DEFERRAL_POLICY_DEFAULT` 的系统/核心应用将被视为 `DEFERRAL_POLICY_UNTIL_ACTIVE`，从而减少不必要的唤醒。

### 21.4.12 广播投递组策略（Broadcast Delivery Group Policies）

`BroadcastOptions` 中的 `DeliveryGroupPolicy` 控制系统如何处理向同一接收器的多次广播：

| 策略 | 行为 |
|--------|----------|
| `DELIVERY_GROUP_POLICY_ALL` | 投递每一个广播（默认） |
| `DELIVERY_GROUP_POLICY_MOST_RECENT` | 仅投递最新匹配的广播 |
| `DELIVERY_GROUP_POLICY_MERGED` | 合并所有匹配广播的额外数据（extras） |

`DELIVERY_GROUP_POLICY_MOST_RECENT` 用于状态更新广播，此时只有最新值才重要（例如，连接状态变化）。这可以防止接收器处理陈旧的中间状态。

### 21.4.13 BroadcastSkipPolicy

`BroadcastSkipPolicy`（在 `BroadcastQueue` 的构造函数中引用）决定在投递过程中应跳过哪些接收器：

```java
// BroadcastQueue.java
final @NonNull BroadcastSkipPolicy mSkipPolicy;
```

跳过原因包括：

- 接收器的包已停止或被禁用
- 接收器的包已被挂起（suspended）
- 接收器处于崩溃状态
- 后台执行限制适用
- 接收器不满足权限要求
- 接收器被 `excludedPackages` 或 `excludedPermissions` 排除
- 接收器的应用处于冻结（frozen）或休眠（hibernation）状态

每次跳过都记录在 `BroadcastRecord` 的 `deliveryReasons` 数组中，为调试广播投递问题提供详细的审计跟踪（audit trails）。

### 21.4.14 BroadcastHistory

`BroadcastHistory` 类（存储在 `BroadcastQueue.mHistory` 中）维护最近广播投递的历史记录，用于调试目的。当你运行以下命令时，此历史记录会被转储（dumped）：

```bash
adb shell dumpsys activity broadcasts
```

历史记录包括：

- Intent 动作和数据
- 发送方包名和 UID
- 接收器列表及其投递状态
- 时间信息（入队、派发、完成）
- 发生的任何 ANR

### 21.4.15 后台广播限制：历史演变

对清单接收器的隐式广播限制在 Android 各个版本中不断演变：

| Android 版本 | API | 变更 |
|----------------|-----|--------|
| 7.0 (Nougat) | 24 | 移除了 `ACTION_NEW_PICTURE` 和 `ACTION_NEW_VIDEO` |
| 8.0 (Oreo) | 26 | 大多数隐式广播被阻止投递到清单接收器 |
| 9.0 (Pie) | 28 | `ACTION_BATTERY_CHANGED` 不再投递到清单接收器 |
| 10 (Q) | 29 | 无新限制 |
| 11 (R) | 30 | 包可见性影响广播解析 |
| 12 (S) | 31 | 对有意图过滤器的组件要求 `exported` 属性 |
| 13 (T) | 33 | 上下文注册的接收器需要导出（export）标志 |
| 14 (U) | 34 | 进一步收紧动态接收器注册 |

后台限制的变通方案：

1. 使用 `JobScheduler` 或 `WorkManager` 进行延迟工作
2. 在运行时动态注册接收器
3. 使用显式 Intent（针对特定组件）
4. 使用 `FLAG_RECEIVER_INCLUDE_BACKGROUND`（仅限系统）
## 21.5 应用链接（App Links）与深层链接（Deep Links）

应用链接（App Links）与深层链接（Deep Links）允许 HTTP/HTTPS 网址直接在应用中打开，而不是在浏览器中。AOSP 的实现涉及 IntentFilter 验证、数字资产链接（Digital Asset Links）以及 DomainVerificationManager。

### 21.5.1 深层链接 vs 应用链接

**深层链接**是指向应用中特定屏幕的任意 URI。它们需要带有匹配 URI 模式的 Intent 过滤器（intent filter），但无需验证。如果多个应用处理相同的 URI，用户会看到歧义消除对话框。

**应用链接**（Android 6.0+）是经过验证的深层链接。应用通过数字资产链接证明对网络域的所有权，系统会在应用中自动打开已验证的链接，无需歧义消除对话框。

```mermaid
flowchart TD
    A[User clicks https://example.com/path] --> B{Link Type}
    B --> C[Deep Link: Any app with matching filter]
    B --> D[App Link: Verified domain ownership]
    C --> E{Multiple handlers?}
    E -->|Yes| F[Disambiguation dialog]
    E -->|No| G[Open in matching app]
    D --> H{Domain verified?}
    H -->|Yes| I[Open directly in verified app]
    H -->|No| J[Fall back to disambiguation]
```

### 21.5.2 应用链接的 Intent 过滤器

一个应用链接 Intent 过滤器必须声明：

```xml
<intent-filter android:autoVerify="true">
    <action android:name="android.intent.action.VIEW" />
    <category android:name="android.intent.category.DEFAULT" />
    <category android:name="android.intent.category.BROWSABLE" />
    <data android:scheme="https"
          android:host="example.com"
          android:pathPrefix="/products" />
</intent-filter>
```

`android:autoVerify="true"` 属性触发域验证。`IntentFilter` 类通过以下方式跟踪：

```java
// IntentFilter.java
private static final int STATE_VERIFY_AUTO         = 0x00000001;
private static final int STATE_NEED_VERIFY         = 0x00000010;
private static final int STATE_NEED_VERIFY_CHECKED = 0x00000100;
private static final int STATE_VERIFIED            = 0x00001000;

private int mVerifyState;
```

### 21.5.3 验证资格

并非所有带有 `autoVerify` 的过滤器都需要验证。`needsVerification()` 方法检查相关要求：

```java
// IntentFilter.java, line ~754
public final boolean needsVerification() {
    return getAutoVerify() && handlesWebUris(true);
}
```

`handlesWebUris(true)` 方法验证以下内容：

1. 过滤器处理 `ACTION_VIEW`
2. 过滤器包含 `CATEGORY_BROWSABLE`
3. 过滤器声明至少一个 scheme
4. 当 `onlyWebSchemes=true` 时，所有声明的 scheme 都是 `http` 或 `https`

```java
// IntentFilter.java, line ~704
public final boolean handlesWebUris(boolean onlyWebSchemes) {
    if (!hasAction(Intent.ACTION_VIEW)
        || !hasCategory(Intent.CATEGORY_BROWSABLE)
        || mDataSchemes == null
        || mDataSchemes.size() == 0) {
        return false;
    }
    final int N = mDataSchemes.size();
    for (int i = 0; i < N; i++) {
        final String scheme = mDataSchemes.get(i);
        final boolean isWebScheme =
                SCHEME_HTTP.equals(scheme) || SCHEME_HTTPS.equals(scheme);
        if (onlyWebSchemes) {
            if (!isWebScheme) return false;
        } else {
            if (isWebScheme) return true;
        }
    }
    return onlyWebSchemes;
}
```

### 21.5.4 数字资产链接（Digital Asset Links）

域验证使用数字资产链接协议。系统会获取：

```
https://example.com/.well-known/assetlinks.json
```

该 JSON 文件必须包含：

```json
[{
    "relation": ["delegate_permission/common.handle_all_urls"],
    "target": {
        "namespace": "android_app",
        "package_name": "com.example.app",
        "sha256_cert_fingerprints": [
            "AA:BB:CC:DD:EE:FF:00:11:22:33:44:55:66:77:88:99:..."
        ]
    }
}]
```

`DomainVerificationManager` 服务管理验证状态。其源码位于：

```
frameworks/base/services/core/java/com/android/server/pm/verify/domain/
```

```mermaid
sequenceDiagram
    participant Install as Package Install
    participant PMS as PackageManagerService
    participant DVM as DomainVerificationManager
    participant Net as Network
    participant Web as example.com

    Install->>PMS: Install package with autoVerify filter
    PMS->>DVM: Schedule domain verification
    DVM->>Net: HTTP GET https://example.com/.well-known/assetlinks.json
    Net->>Web: Request
    Web-->>Net: assetlinks.json
    Net-->>DVM: Response
    DVM->>DVM: Verify package name + cert fingerprint
    alt Verification succeeds
        DVM->>PMS: Mark domain as verified
        Note over PMS: Future intents for this domain go directly to app
    else Verification fails
        DVM->>PMS: Mark as unverified
        Note over PMS: User sees disambiguation dialog
    end
```

### 21.5.5 intent:// Scheme

`intent://` scheme 允许网页直接创建 Intent：

```
intent://scan/#Intent;scheme=zxing;package=com.google.zxing.client.android;end
```

此 URI 由 `Intent.parseUri()` 解析，创建一个具有以下属性的 Intent：

- scheme: `zxing`
- package: `com.google.zxing.client.android`
- action: `android.intent.action.VIEW`（默认）

浏览器使用该 scheme 启动具有特定 intent 的应用。如果目标应用未安装，浏览器可以选择使用 intent URI 中的 `S.browser_fallback_url` extras 重定向到 Play 商店。

### 21.5.6 应用链接验证时机

域验证在软件包安装时触发。系统会为所有具有 `autoVerify="true"` 且满足 `needsVerification()` 条件的 Intent 过滤器调度验证任务。

验证过程具有几个重要的时间特性：

1. **验证是异步的**：应用立即安装；验证在后台进行
2. **需要网络**：验证需要网络访问以获取 assetlinks.json
3. **重试行为**：如果由于网络问题导致验证失败，系统可能会稍后重试
4. **多域处理**：如果应用声明了多个域，那么所有域都必须成功验证，才能使其中任何一个域的自动链接生效
5. **重新验证**：当应用更新时，如果 Intent 过滤器发生更改，可能会重新触发验证

```mermaid
sequenceDiagram
    participant PM as PackageManager
    participant DV as DomainVerifier
    participant Net as Network

    PM->>DV: Package installed with autoVerify filters
    DV->>DV: Extract all unique domains
    loop For each domain
        DV->>Net: Fetch /.well-known/assetlinks.json
        alt Success
            Net-->>DV: Valid JSON with matching entry
            DV->>DV: Mark domain as verified
        else Network error
            Net-->>DV: Timeout/error
            DV->>DV: Mark as pending, schedule retry
        else Invalid JSON
            Net-->>DV: Missing/invalid assetlinks
            DV->>DV: Mark domain as denied
        end
    end
    DV->>PM: Update verification state
```

### 21.5.7 测试应用链接

Android 工具链提供了多种测试应用链接的机制：

```bash
# Check current state
adb shell pm get-app-links --user cur com.example.app

# Manually approve a domain (for testing)
adb shell pm set-app-links --package com.example.app 2 example.com

# Reset all verification
adb shell pm set-app-links --package com.example.app 0 all

# Re-trigger verification
adb shell pm verify-app-links --re-verify com.example.app

# Test with a URL launch
adb shell am start -a android.intent.action.VIEW \
    -c android.intent.category.BROWSABLE \
    -d "https://example.com/products/123"
```

数字资产链接 JSON 可以通过以下方式验证：
```
https://digitalassetlinks.googleapis.com/v1/statements:list?source.web.site=https://example.com
```

### 21.5.8 验证状态管理

域验证状态是针对每个用户和每个软件包的。可能的状态如下：

| 状态 | 含义 |
|------|------|
| `STATE_NO_RESPONSE` | 尚未尝试验证或无响应 |
| `STATE_SUCCESS` | 域验证成功 |
| `STATE_DENIED` | 验证失败（域不匹配） |
| `STATE_MIGRATED` | 状态已从旧系统迁移 |
| `STATE_RESTORED` | 状态已从备份恢复 |

用户还可以通过“设置”手动管理应用链接设置，这会覆盖自动验证状态。

---
## 21.6 Intent Filters（意图过滤器）

Intent Filters 是用于解析 Intents 的匹配模式。它们在 `IntentFilter` 类中定义，并通过 XML 在 `AndroidManifest.xml` 中声明。

### 21.6.1 IntentFilter 内部结构

```
frameworks/base/core/java/android/content/IntentFilter.java
```

IntentFilter 类为每个匹配维度维护了独立的集合：

```java
// IntentFilter.java, line ~335
private int mPriority;
private int mOrder;
private final ArraySet<String> mActions;
private ArrayList<String> mCategories = null;
private ArrayList<String> mDataSchemes = null;
private ArrayList<PatternMatcher> mDataSchemeSpecificParts = null;
private ArrayList<AuthorityEntry> mDataAuthorities = null;
private ArrayList<PatternMatcher> mDataPaths = null;
private ArrayList<UriRelativeFilterGroup> mUriRelativeFilterGroups = null;
private ArrayList<String> mStaticDataTypes = null;
private ArrayList<String> mDataTypes = null;
private ArrayList<String> mMimeGroups = null;
private boolean mHasStaticPartialTypes = false;
private boolean mHasDynamicPartialTypes = false;
private PersistableBundle mExtras = null;
private int mVerifyState;
```

### 21.6.2 过滤器匹配规则

IntentFilter 文档（从第 ~102 行开始）定义了精确的匹配规则：

```mermaid
flowchart TD
    subgraph "Action Match"
        A1[Intent.action] --> A2{In filter.mActions?}
        A2 -->|Yes| A3[Action PASS]
        A2 -->|No| A4[Action FAIL]
    end

    subgraph "Category Match"
        C1[Intent.categories] --> C2{ALL in filter.mCategories?}
        C2 -->|Yes| C3[Category PASS]
        C2 -->|No| C4[Category FAIL]
    end

    subgraph "Data Match"
        D1[Intent data + type] --> D2{Filter has schemes?}
        D2 -->|Yes| D3{Scheme matches?}
        D3 -->|Yes| D4{Authority matches?}
        D4 -->|Yes| D5{Path matches?}
        D5 -->|Yes| D6[Data PASS]
        D3 -->|No| D7[Data FAIL]
        D4 -->|No| D7
        D5 -->|No| D7
        D2 -->|No| D8{Scheme is content/file/empty?}
        D8 -->|Yes| D9{Type matches?}
        D8 -->|No| D7
        D9 -->|Yes| D6
        D9 -->|No| D10[Type FAIL]
    end

    A3 --> C1
    C3 --> D1
```

**来自源代码 Javadoc 的关键规则：**

1. **Action**：若过滤器指定了 Action，则 Intent 的 Action 必须与其一匹配。若过滤器未指定任何 Action，则它只匹配不带 Action 的 Intent（但这很少有用）。

2. **Data Type（数据类型）**：MIME 类型匹配是**区分大小写**的（与 RFC MIME 不同）。始终使用小写。支持通配符：`audio/*` 匹配 `audio/mpeg`。

3. **Data Scheme（数据方案）**：同样**区分大小写**。始终使用小写。

4. **Data Authority（数据权威机构）**：区分大小写的主机匹配。通配符子域名匹配使用 `*` 前缀（例如，`*.example.com`）。

5. **Data Path（数据路径）**：支持字面量、前缀、后缀、简单 glob 和高级 glob 模式（通过 `PatternMatcher`）。

6. **Categories（类别）**：Intent 中的所有 Category 都必须出现在过滤器中。过滤器中额外的 Category 将被忽略。

### 21.6.3 Match Quality 常量（匹配质量）

匹配质量是一个位掩码，结合了一个类别常量和一个调整值：

```java
// IntentFilter.java
public static final int MATCH_CATEGORY_MASK     = 0xfff0000;
public static final int MATCH_ADJUSTMENT_MASK   = 0x000ffff;
public static final int MATCH_ADJUSTMENT_NORMAL = 0x8000;
```

类别值构成一个特异性层次结构：

```
MATCH_CATEGORY_EMPTY (0x0100000)
  < MATCH_CATEGORY_SCHEME (0x0200000)
    < MATCH_CATEGORY_HOST (0x0300000)
      < MATCH_CATEGORY_PORT (0x0400000)
        < MATCH_CATEGORY_PATH (0x0500000)
          < MATCH_CATEGORY_SCHEME_SPECIFIC_PART (0x0580000)
            < MATCH_CATEGORY_TYPE (0x0600000)
```

当多个过滤器匹配时，匹配质量最高的获胜。

### 21.6.4 AuthorityEntry

内部类 `AuthorityEntry` 处理主机和端口匹配：

```java
// IntentFilter.java, line ~1120 (approximate)
public static final class AuthorityEntry {
    private final String mOrigHost;
    private final String mHost;
    private final boolean mWild;    // true if host starts with "*."
    private final int mPort;

    public int match(Uri data, boolean wildcardSupported) {
        String host = data.getHost();
        if (host == null) return NO_MATCH_DATA;

        if (mWild) {
            if (host.length() < mHost.length()) return NO_MATCH_DATA;
            host = host.substring(host.length() - mHost.length());
        }
        if (host.compareToIgnoreCase(mHost) != 0) return NO_MATCH_DATA;

        if (!wildcardSupported && mPort >= 0) {
            if (mPort != data.getPort()) return NO_MATCH_DATA;
            return MATCH_CATEGORY_PORT;
        }
        return MATCH_CATEGORY_HOST;
    }
}
```

请注意，IntentFilter 中的 Authority 匹配对主机部分使用了 `compareToIgnoreCase`，尽管通用规则声明了区分大小写。这是因为在比较过程中特别对主机进行了小写化处理，而其他方面（如方案、类型）则没有。

### 21.6.5 Priority（优先级）

`mPriority` 字段影响匹配组件被考虑的顺序。系统定义了两个哨兵值：

```java
// IntentFilter.java
public static final int SYSTEM_HIGH_PRIORITY = 1000;
public static final int SYSTEM_LOW_PRIORITY = -1000;
```

应用绝不应使用等于或高于 `SYSTEM_HIGH_PRIORITY` 的优先级。实际上，在解析 Activity 时，系统会截断应用声明的优先级，以防止普通应用抢占系统组件。优先级也用于解析首选 Activity，对于有序广播，它决定了投递顺序。

截断发生在包扫描期间，而非调度时，由 `ComponentResolver.adjustPriority()` 完成
(`frameworks/base/services/core/java/com/android/server/pm/resolution/ComponentResolver.java:493`)。
当注册包的组件时，`addAllComponents()` 收集该包的 Activity Intent 过滤器，并对每一个运行 `adjustPriority()`
(`ComponentResolver.java:202`)。该方法只会降低优先级，永远不会提高优先级：已声明 `priority <= 0` 的过滤器保持不变，其余规则如下：

- **非特权应用。** 任何正数优先级被截断为 `0`。普通应用根本不能在 Activity 上声明高于零的优先级。
- **特权应用，受保护的 Action。** 对于解析器的 `PROTECTED_ACTIONS` 集合（`ACTION_SEND`、`ACTION_SENDTO`、`ACTION_SEND_MULTIPLE`、`ACTION_VIEW`）中的受保护 Action，即使是特权应用的过滤器也会被上限限制为 `0`。一个例外是设置向导，以 `CATEGORY_SETUP_WIZARD` 标识，它保留其请求的任何优先级。由于在扫描完所有系统包之前无法识别设置向导，受保护的过滤器被存放在 `mProtectedFilters` 中，并在后续过程中重新评估。
- **系统映像上的特权应用。** 随系统分区提供的特权应用对于非保护 Action 保留其请求的优先级。
- **特权应用的非捆绑更新。** 当特权系统应用从系统映像外进行更新时，更新版本的过滤器会与原始系统版本进行比较。如果未找到等效过滤器，或者 Action、Category、Scheme 或 Authority 未构成某个系统过滤器的子集，则优先级将被截断为 `0`。否则，它将被限制为匹配的系统过滤器所声明的最高优先级，这使得更新无法悄悄提升自身的优先级。

有两个细节值得厘清。首先，`adjustPriority()` 仅针对 Activity 过滤器运行：接收器的注册方式是 `newIntents == null`
(`ComponentResolver.java:367`)，因此清单中声明的 Receiver 优先级不会通过此路径被截断。其次，这与 `PackageImpl.capPermissionPriorities()`
(`frameworks/base/core/java/com/android/internal/pm/parsing/pkg/PackageImpl.java:3127`) 无关，后者将 `<permission-group>` 声明的优先级置零，与 Intent 过滤器的 `mPriority` 完全无关。

### 21.6.6 Auto-Verify（自动验证）

Intent 过滤器上的 `autoVerify` 属性存储在 `mVerifyState` 中：

```java
// IntentFilter.java
private static final int STATE_VERIFY_AUTO         = 0x00000001;
private static final int STATE_NEED_VERIFY         = 0x00000010;
private static final int STATE_NEED_VERIFY_CHECKED = 0x00000100;
private static final int STATE_VERIFIED            = 0x00001000;
```

当 Intent 过滤器具有 `autoVerify="true"` 并处理 Web URI（使用 ACTION_VIEW 和 CATEGORY_BROWSABLE 的 http/https）时，系统会在安装时启动域名验证。第 21.5.6 节对此进行了详细介绍。

### 21.6.7 UriRelativeFilterGroup（现代新增内容）

较新的 AOSP 版本添加了 `UriRelativeFilterGroup`，以实现更精细的 URI 匹配。这由 `FLAG_RELATIVE_REFERENCE_INTENT_FILTERS` 功能标志控制：

```java
// IntentFilter.java, line ~1620
@FlaggedApi(Flags.FLAG_RELATIVE_REFERENCE_INTENT_FILTERS)
public final void addUriRelativeFilterGroup(@NonNull UriRelativeFilterGroup group) {
    Objects.requireNonNull(group);
    if (mUriRelativeFilterGroups == null) {
        mUriRelativeFilterGroups = new ArrayList<>();
    }
    mUriRelativeFilterGroups.add(group);
}
```

URI 相对过滤器组允许对查询参数和片段进行匹配，这是标准数据路径匹配所不支持的。组在路径匹配之后进行评估，并按照组添加的顺序进行匹配。

### 21.6.8 XML 声明

清单中的 Intent 过滤器映射到内部数据结构：

```xml
<intent-filter android:priority="0" android:autoVerify="false">
    <!-- Actions: one or more -->
    <action android:name="android.intent.action.VIEW" />
    <action android:name="android.intent.action.EDIT" />

    <!-- Categories: zero or more -->
    <category android:name="android.intent.category.DEFAULT" />
    <category android:name="android.intent.category.BROWSABLE" />

    <!-- Data: zero or more, combined conjunctively -->
    <data android:scheme="https"
          android:host="example.com"
          android:port="443"
          android:pathPrefix="/api/"
          android:mimeType="application/json" />
</intent-filter>
```

每个 `<action>` 添加到 `mActions`。每个 `<category>` 添加到 `mCategories`。`<data>` 元素的属性分布在多个内部集合中：scheme 到 `mDataSchemes`，host+port 到 `mDataAuthorities`，path/pathPrefix/pathPattern 到 `mDataPaths`，mimeType 到 `mDataTypes`。

**重要提示**：单个 `<intent-filter>` 内的多个 `<data>` 元素是被组合处理的，并非独立对待。一个带有两个 `<data>` 元素的过滤器会创建所有 scheme、host 和 path 的笛卡尔积。要匹配独立的 URI 模式，请使用单独的 `<intent-filter>` 块。

### 21.6.9 常见的 IntentFilter 模式

**模式 1：应用启动器入口点**

```xml
<intent-filter>
    <action android:name="android.intent.action.MAIN" />
    <category android:name="android.intent.category.LAUNCHER" />
</intent-filter>
```

不需要 `CATEGORY_DEFAULT`，因为启动器使用显式 Intent。

**模式 2：分享目标（接收共享内容）**

```xml
<intent-filter>
    <action android:name="android.intent.action.SEND" />
    <category android:name="android.intent.category.DEFAULT" />
    <data android:mimeType="image/*" />
</intent-filter>
<intent-filter>
    <action android:name="android.intent.action.SEND" />
    <category android:name="android.intent.category.DEFAULT" />
    <data android:mimeType="text/plain" />
</intent-filter>
<intent-filter>
    <action android:name="android.intent.action.SEND_MULTIPLE" />
    <category android:name="android.intent.category.DEFAULT" />
    <data android:mimeType="image/*" />
</intent-filter>
```

注意：针对不同的 MIME 类型使用独立的过滤器，而非组合在一个过滤器中。

**模式 3：自定义 Scheme 深层链接**

```xml
<intent-filter>
    <action android:name="android.intent.action.VIEW" />
    <category android:name="android.intent.category.DEFAULT" />
    <category android:name="android.intent.category.BROWSABLE" />
    <data android:scheme="myapp" android:host="open" android:pathPrefix="/item/" />
</intent-filter>
```

这会处理如 `myapp://open/item/123` 的 URI。

**模式 4：HTTPS 应用链接（已验证）**

```xml
<intent-filter android:autoVerify="true">
    <action android:name="android.intent.action.VIEW" />
    <category android:name="android.intent.category.DEFAULT" />
    <category android:name="android.intent.category.BROWSABLE" />
    <data android:scheme="https" android:host="www.example.com" />
    <data android:pathPrefix="/products/" />
    <data android:pathPrefix="/categories/" />
</intent-filter>
```

**模式 5：内容提供者数据查看器**

```xml
<intent-filter>
    <action android:name="android.intent.action.VIEW" />
    <action android:name="android.intent.action.EDIT" />
    <category android:name="android.intent.category.DEFAULT" />
    <data android:mimeType="vnd.android.cursor.item/vnd.example.note" />
</intent-filter>
```

这会匹配带有 `content:` URI 且解析为指定 MIME 类型的 Intent。

**模式 6：服务绑定过滤器**

```xml
<service android:name=".MyService" android:exported="true"
         android:permission="com.example.BIND_MY_SERVICE">
    <intent-filter>
        <action android:name="com.example.action.BIND_SERVICE" />
    </intent-filter>
</service>
```

服务不需要 `CATEGORY_DEFAULT`。

### 21.6.10 PatternMatcher 类型

`PatternMatcher` 类（用于路径和 SSP 匹配）支持五种模式类型：

| 类型 | 常量 | 行为 |
|------|----------|----------|
| Literal | `PATTERN_LITERAL` | 精确字符串匹配 |
| Prefix | `PATTERN_PREFIX` | 如果字符串以模式开头，则匹配 |
| Simple glob | `PATTERN_SIMPLE_GLOB` | `*` 匹配任意序列，`.` 为字面量 |
| Advanced glob | `PATTERN_ADVANCED_GLOB` | 支持 `[`、`]`、`{`、`}` 的完整 glob |
| Suffix | `PATTERN_SUFFIX` | 如果字符串以模式结尾，则匹配 |

`PATTERN_SIMPLE_GLOB` 是最常用的。与正则不同，`.` 是字面量字符，而非通配符。`*` 通配符匹配零个或多个字符。示例：

- `"/products/*"` 匹配 `/products/`、`/products/123` 和 `/products/123/details`
- `"/items/.*\\.json"` 匹配 `/items/data.json` 和 `/items/list.json`
- `"*.pdf"` 作为后缀匹配任何以 `.pdf` 结尾的字符串

---
## 21.7 跨配置文件 Intent（Cross-Profile Intents）

Android 的工作资料（Work Profile）功能在单个设备上创建独立的用户空间。默认情况下，Intent 不会跨越配置文件边界。`CrossProfileIntentFilter`（跨配置文件 Intent 过滤器）机制提供了受控的转发能力。

### 21.7.1 跨配置文件 Intent 过滤器（CrossProfileIntentFilter）

```
frameworks/base/services/core/java/com/android/server/pm/CrossProfileIntentFilter.java
```

`CrossProfileIntentFilter` 继承自 `WatchedIntentFilter`（受监视的 Intent 过滤器），并添加了跨配置文件路由元数据：

```java
// CrossProfileIntentFilter.java, line ~42
class CrossProfileIntentFilter extends WatchedIntentFilter {
    private static final String ATTR_TARGET_USER_ID = "targetUserId";
    private static final String ATTR_FLAGS = "flags";
    private static final String ATTR_OWNER_PACKAGE = "ownerPackage";
    private static final String ATTR_ACCESS_CONTROL = "accessControl";

    public static final int FLAG_IS_PACKAGE_FOR_FILTER = 0x00000008;
    public static final int FLAG_ALLOW_CHAINED_RESOLUTION = 0x00000010;
}
```

当解析隐式 Intent 时，系统会检查是否有任何 `CrossProfileIntentFilter` 匹配。如果找到匹配项，解析过程还会查询目标用户的配置文件以寻找匹配的组件。

### 21.7.2 访问控制级别

`CrossProfileIntentFilter` 定义了三个访问控制级别：

```java
// CrossProfileIntentFilter.java
public static final int ACCESS_LEVEL_ALL = 0;            // Any caller can modify
public static final int ACCESS_LEVEL_SYSTEM = 10;        // Only system can modify
public static final int ACCESS_LEVEL_SYSTEM_ADD_ONLY = 20; // System add, no removal
```

这些级别可防止对跨配置文件路由规则的恶意修改。`ACCESS_LEVEL_SYSTEM_ADD_ONLY` 是最严格的级别：一旦系统添加了一条规则，任何调用者都无法将其移除或修改。

### 21.7.3 跨配置文件解析流程

```mermaid
flowchart TD
    A[Intent from Work Profile] --> B[PackageManagerService.resolveIntent]
    B --> C[Resolve in current user's profile]
    C --> D[Check CrossProfileIntentFilters]
    D --> E{Any CPIF matches?}
    E -->|No| F[Return local results only]
    E -->|Yes| G[Resolve in target user's profile]
    G --> H[Merge results]
    H --> I{FLAG_ALLOW_CHAINED_RESOLUTION?}
    I -->|Yes| J[Also check profiles linked from target]
    I -->|No| K[Return merged results]
    J --> K
    K --> L[IntentForwarderActivity wraps for cross-profile delivery]
```

`IntentForwarderActivity`（Intent 转发活动，即 `com.android.internal.app.IntentForwarderActivity`）是执行实际跨配置文件转发的系统组件。来自跨配置文件解析的 `ResolveInfo`（解析信息）对象带有一个 `userHandle` 字段，用于标识其来源。

### 21.7.4 默认跨配置文件过滤器

系统在个人和工作资料之间建立默认的跨配置文件 Intent 过滤器：

```
frameworks/base/services/core/java/com/android/server/pm/DefaultCrossProfileIntentFiltersUtils.java
```

这些默认设置确保基本功能可以在配置文件之间正常运作：

- 网页浏览 Intent 可以跨配置文件解析
- 通话 Intent 能到达正确的拨号器
- 短信 Intent 可以跨配置文件
- 相机拍摄 Intent 可以从任一配置文件工作

设备管理员可以使用 `DevicePolicyManager`（设备策略管理器）API 添加或移除跨配置文件 Intent 过滤器。

### 21.7.5 跨配置文件 Intent 解析引擎（CrossProfileIntentResolverEngine）

用于处理跨配置文件查询的解析引擎：

```
frameworks/base/services/core/java/com/android/server/pm/CrossProfileIntentResolverEngine.java
frameworks/base/services/core/java/com/android/server/pm/CrossProfileResolver.java
frameworks/base/services/core/java/com/android/server/pm/DefaultCrossProfileResolver.java
```

这些类实现了以下算法：

1. 检查源用户是否有任何跨配置文件 Intent 过滤器
2. 评估 Intent 是否与这些过滤器匹配
3. 查询目标用户的 `PackageManager`（包管理器）以寻找匹配的组件
4. 构造引用了 `IntentForwarderActivity` 的 `ResolveInfo` 条目
5. 处理涉及多个配置文件时的链式解析
## 21.8 受保护的广播（Protected Broadcasts）

受保护的广播是仅允许系统（UID 1000 / system_server）发送的动作（action）。它们是一种安全机制，用于防止应用伪造关键系统事件。

### 21.8.1 声明

受保护的广播在系统软件包的 `AndroidManifest.xml` 文件中使用 `<protected-broadcast>` 标签声明：

```xml
<!-- From frameworks/base/core/res/AndroidManifest.xml -->
<protected-broadcast android:name="android.intent.action.BOOT_COMPLETED" />
<protected-broadcast android:name="android.intent.action.PACKAGE_ADDED" />
<protected-broadcast android:name="android.intent.action.PACKAGE_REMOVED" />
<protected-broadcast android:name="android.intent.action.BATTERY_CHANGED" />
<protected-broadcast android:name="android.intent.action.TIME_SET" />
<protected-broadcast android:name="android.intent.action.TIMEZONE_CHANGED" />
<!-- ... hundreds more ... -->
```

### 21.8.2 执行机制

包管理器服务（PackageManagerService）维护一组受保护的广播动作：

```
frameworks/base/services/core/java/com/android/server/pm/PackageManagerService.java
```

在扫描软件包期间，每条 `<protected-broadcast>` 声明都会被添加到 `mProtectedBroadcasts` 中。当广播被发送时，活动管理器服务（ActivityManagerService）会检查：

```mermaid
flowchart TD
    A[App sends broadcast with action X] --> B{Is X a protected broadcast?}
    B -->|No| C[Allow: normal broadcast delivery]
    B -->|Yes| D{Is caller system UID or root?}
    D -->|Yes| E[Allow: system can send protected broadcasts]
    D -->|No| F[Reject: SecurityException]
    F --> G[Log warning: non-system sender of protected broadcast]
```

### 21.8.3 常见的受保护广播

| 动作（Action） | 用途（Purpose） |
|--------|---------|
| `ACTION_BOOT_COMPLETED` | 设备已完成启动 |
| `ACTION_SHUTDOWN` | 设备正在关机 |
| `ACTION_PACKAGE_ADDED` | 新软件包已安装 |
| `ACTION_PACKAGE_REMOVED` | 软件包已卸载 |
| `ACTION_PACKAGE_CHANGED` | 软件包组件状态已更改 |
| `ACTION_BATTERY_CHANGED` | 电池电量或状态已更改 |
| `ACTION_POWER_CONNECTED` | 外部电源已连接 |
| `ACTION_POWER_DISCONNECTED` | 外部电源已断开 |
| `ACTION_TIME_CHANGED` | 系统时间已明确设置 |
| `ACTION_TIMEZONE_CHANGED` | 时区已更改 |
| `ACTION_LOCALE_CHANGED` | 系统区域设置已更改 |
| `ACTION_CONFIGURATION_CHANGED` | 设备配置已更改 |
| `ACTION_SCREEN_ON` | 屏幕已开启 |
| `ACTION_SCREEN_OFF` | 屏幕已关闭 |
| `ACTION_USER_PRESENT` | 用户已解锁设备 |

### 21.8.4 受保护的广播为何重要

若没有保护，任何应用都可以发送 `ACTION_BOOT_COMPLETED`，并诱使接收器在任意时间执行启动后初始化操作。或者，应用可以通过伪造的软件包名称发送 `ACTION_PACKAGE_REMOVED`，从而扰乱软件包跟踪逻辑。

受保护的广播是 Android 纵深防御策略的一部分。尽管广播接收器应当验证其收到的输入，但阻止系统事件被伪造能从根本上消除一整类攻击。
## 21.9 Intent 安全

Intent 是一种强大的跨进程通信（IPC）机制，滥用会引发安全漏洞。
本节介绍安全模型及框架的防御措施。

### 21.9.1 显式组件规则

最重要的安全原则：**当目标已知时，务必使用显式 Intent**。
恶意应用可以通过声明匹配的 intent-filter 拦截隐式 Intent。

```kotlin
// 安全：显式指定组件
val intent = Intent(this, TargetActivity::class.java)

// 不安全：隐式 intent 可被拦截
val intent = Intent("android.intent.action.VIEW")
```

### 21.9.2 `exported` 属性

组件必须显式声明为导出，才能接收来自其他应用的 Intent：

```xml
<!-- 安全：明确设置 exported -->
<activity
    android:name=".PublicActivity"
    android:exported="true">
    <intent-filter>
        <action android:name="android.intent.action.VIEW" />
    </intent-filter>
</activity>

<!-- 安全：内部活动，仅限本应用 -->
<activity
    android:name=".InternalActivity"
    android:exported="false" />
```

从 Android 12（API 31）开始，任何带有 intent-filter 的组件都必须显式设置 `exported` 属性。
此前，带有 intent-filter 会自动使组件成为已导出。

```mermaid
flowchart TD
    A[组件有 intent-filter？] -->|是| B{已显式设置 exported？}
    A -->|否| C{android:exported="true"？}
    B -->|是| D[使用指定的值]
    B -->|否 API≥31| E[构建错误：必须设置 exported]
    B -->|否 API<31| F[默认导出，但可能泄露]
    C -->|是| G[导出]
    C -->|否| H[仅本应用内部]
```

### 21.9.3 广播的权限检查

广播支持双向权限检查：

**发送方权限**：发送方可以要求接收方持有某项权限：

```kotlin
sendBroadcast(
    Intent("com.example.MY_ACTION"),
    Manifest.permission.ACCESS_FINE_LOCATION
)
```

只有持有 `ACCESS_FINE_LOCATION` 权限的接收方才能收到该广播。

**接收方权限**：接收方可以要求发送方持有某项权限：

```xml
<receiver android:name=".MyReceiver"
    android:exported="true"
    android:permission="com.example.MY_PERMISSION">
    <intent-filter>
        <action android:name="com.example.MY_ACTION"/>
    </intent-filter>
</receiver>
```

```kotlin
// 发送方必须声明并持有 com.example.MY_PERMISSION
sendBroadcast(Intent("com.example.MY_ACTION"))
```

只有持有 `com.example.MY_PERMISSION` 的发送方才能把广播发送给此接收方。

```mermaid
sequenceDiagram
    participant 发送方
    participant 系统
    participant 接收方

    发送方->>系统: sendBroadcast(intent, receiverPermission)
    系统->>系统: 检查发送方权限
    系统->>接收方: 仅当接收方持有 senderPermission 时投递
    接收方->>系统: 注册时要求 senderPermission
```

### 21.9.4 Intent 重定向防护

`prevent_intent_redirect` 特性通过 `FLAG_PREVENT_INTENT_REDIRECT` 和 `preventIntentRedirect()` 标志访问器呈现，
用于防御一类混淆代理（confused deputy）攻击：一个应用在某个 Intent 的 extra 中嵌入另一个 Intent，
而某个有特权的接收方盲目地重新启动该 Intent。该标志被导入到 `Intent.java` 中：

```java
/**
 * Flag to indicate that this Intent should not be subject to
 * intent redirection.  The creator of this Intent is indicating
 * that the receiver should not forward it to another component,
 * and that the intent should only be delivered to the component
 * it was originally addressed to.
 */
public static final int FLAG_PREVENT_INTENT_REDIRECT = 1 << 28;
```

在 Android 17 的代码树中，这不再是一个简单的布尔值：它是一个连接好的**创建者令牌（creator-token）**系统。
当 Intent 在其 extra 或 ClipData 中携带嵌套的 Intent 时，系统会为每个嵌套 Intent 打上标识创建者的令牌，
并记录哪些 extra 键包含这些嵌套 Intent；这样，当内部 Intent 随后被启动时，平台可以重新检查原始创建者的权限，
而不是重新启动方的权限。该标志定义位于
`frameworks/base/core/java/android/security/responsible_apis_flags.aconfig`
（`name: "prevent_intent_redirect"`，bug `361143368`，`is_fixed_read_only: true`）。
完整的令牌机制及其 `EXTENDED_FLAG_*` 标记将在第 21.11 节介绍。

### 21.9.5 URI 权限授予

Intent 可以携带临时的 URI 权限授予：

```kotlin
val intent = Intent(Intent.ACTION_VIEW).apply {
    data = contentUri
    flags = Intent.FLAG_GRANT_READ_URI_PERMISSION or
            Intent.FLAG_GRANT_WRITE_URI_PERMISSION
}
startActivity(intent)
```

这些授予具有以下特点：

- 临时性（当接收方任务完成时即被撤销，除非是可持久化的）
- 限定于特定 URI（或使用 `FLAG_GRANT_PREFIX_URI_PERMISSION` 限定 URI 前缀）
- 由 `ActivityManagerService` 按进程追踪

`FLAG_GRANT_PERSISTABLE_URI_PERMISSION` 标志允许接收方使用 `ContentResolver.takePersistableUriPermission()` 在重启后仍保留该授权。

### 21.9.6 包可见性过滤

Android 11（API 30）引入了包可见性限制。应用只能看到以下包：

- 通过清单中的 `<queries>` 显式查询的包
- 被诸如 `QUERY_ALL_PACKAGES` 这类宽泛可见性权限覆盖的包
- 系统包
- 应用已经交互过的包

这会影响 Intent 解析：对于不可见的包，`queryIntentActivities()` 不会返回其组件。
然而，即使目标包不可见，启动一个指向特定组件的显式 Intent 仍然有效。

```mermaid
flowchart LR
    A[应用调用 queryIntentActivities] --> B{目标包是否可见？}
    B -->|是| C[返回该包的组件]
    B -->|否| D[不包含该包的组件]
    E[应用启动显式 Intent 到目标组件] --> F[直接启动，无需可见性]
```

### 21.9.7 `CATEGORY_DEFAULT` 要求

一个经常被误解且与安全相关的行为：`Context.startActivity()` 总是会为隐式 Intent 添加 `CATEGORY_DEFAULT`。
这意味着任何希望通过隐式 intent 被发现的活动（Activity）都必须在自己的 filter 中包含 `CATEGORY_DEFAULT`。

这在 Intent 类中有记录（约第 406 行）：

> "另请注意这里提供的 DEFAULT 类别：当组件名称未显式指定时，**必须**提供此类别，
> Context.startActivity 方法才能解析到你的活动。"

实际影响：如果你省略了 `CATEGORY_DEFAULT`，你的活动仍然可以通过 `PackageManager.queryIntentActivities()` 被找到（该方法不会添加默认类别），
但无法通过带有隐式 intent 的 `startActivity()` 启动。这为“可查询但不可直接启动”的活动提供了一种机制。

### 21.9.8 进程边界处的 Intent 校验

当 Intent 跨越进程边界（通过 Binder）时，会进行若干项校验：

1. **Parcel 大小限制**：带有极大 extra 的 Intent 可能超出 Binder 事务缓冲区（通常为 1MB），
   这将导致 `TransactionTooLargeException`。

2. **类型安全**：从 Android 13（API 33）开始，`getParcelableExtra()` 要求传入 class 参数以实现类型安全的反序列化：
   ```kotlin
   // 需要指定类以确保类型安全
   val user: User? = intent.getParcelableExtra("user", User::class.java)
   ```

3. **prepareToLeaveProcess()**：当 Intent 即将跨越进程边界时自动调用。它会验证 URI 权限并执行安全检查。

4. **StrictMode 违规**：在开发模式下，向其他应用传递 file:// URI 会触发 `FileUriExposedException`（API 24+）。必须改用带有适当权限授予的 content URI。

### 21.9.9 广播排除

`BroadcastRecord` 支持细粒度的投递控制：

```java
public final class BroadcastRecord extends Binder {
    // 持有这些权限中任意一个的接收方会被排除在外
    String[] excludedPermissions;
    // 显式被排除在外的包列表
    String[] excludedPackages;
    // ...
}
```

`excludedPermissions` 用于隐私敏感的广播，持有某些权限的接收方不应收到该广播（例如，排除持有 `INTERACT_ACROSS_USERS` 的应用，使其不接收用户特定的广播）。

`excludedPackages` 允许发送方显式阻止特定包接收该广播。

### 21.9.10 安全检查清单

```mermaid
flowchart TD
    A[Intent 安全检查] --> B[是否为已知目标？]
    B -->|是| C[使用显式 Intent 并设置包名]
    B -->|否| D[目标是否需要来自其他应用？]
    D -->|是| E[使用权限保护接收方]
    D -->|否| F[设置 exported=false]
    C --> G[是否需要 URI 访问？]
    E --> G
    F --> G
    G -->|是| H[使用 FLAG_GRANT_*_URI_PERMISSION]
    G -->|否| I[是否包含嵌套 Intent？]
    H --> I
    I -->|是| J[使用 FLAG_PREVENT_INTENT_REDIRECT]
    I -->|否| K[是否使用 PendingIntent？]
    J --> K
    K -->|是| L[使用 FLAG_IMMUTABLE]
    K -->|否| M[审核通过]
    L --> M
```

### 21.9.11 常见的 Intent 安全漏洞

**1. Intent 重定向（混淆代理）**

应用收到一个 Intent，其 extra 中包含另一个 Intent，然后盲目地启动该内部 Intent。
由于启动方可能拥有较高权限（如系统应用），内部 Intent 便以这些权限执行。

```mermaid
sequenceDiagram
    participant 攻击者
    participant 特权应用
    participant 目标

    攻击者->>特权应用: 发送 Intent，extra 中嵌入目标 Intent
    特权应用->>特权应用: 盲目提取嵌套 Intent 并启动
    特权应用->>目标: 以特权权限执行内部 Intent
    注意 目标: 以特权应用的权限执行操作
```

缓解措施：始终验证内部 Intent。检查组件是否属于你的包。绝不要启动来自 extra 的未经验证的 Intent。

**2. Intent 嗅探（中间人攻击）**

恶意应用注册一个与目标应用隐式 Intent 匹配的 intent-filter，从而拦截敏感数据。

```mermaid
sequenceDiagram
    participant 发送方
    participant 恶意应用
    participant 合法应用

    发送方->>系统: sendBroadcast(隐式 Intent)
    系统->>恶意应用: 恶意应用声明了相同的 intent-filter
    系统->>合法应用: 也可能投递给合法应用
    恶意应用->>恶意应用: 窃取 Intent 中的敏感数据
```

缓解措施：敏感操作使用显式 Intent。设置包名以将解析限定到特定应用。

**3. 广播注入**

恶意应用发送一个接收方误认为来自系统的广播。系统操作受到保护广播的防御，但自定义 Action 仍然易受攻击。

缓解措施：使用受权限保护的接收方。通过 `BroadcastReceiver.getSenderApplication()` 或权限检查验证发送方身份。

**4. PendingIntent 劫持**

如果一个可变的、隐式的 PendingIntent 泄露给不受信任的应用，该应用可以修改其中的 Intent 以重定向操作。

缓解措施：使用 `FLAG_IMMUTABLE` 和显式组件。现代 Android 对以 API 34+ 为目标应用的可变隐式 PendingIntent 进行拦截。

**5. 通过 Intent 标志实现的任务劫持**

恶意使用 `FLAG_ACTIVITY_NEW_TASK`、`FLAG_ACTIVITY_CLEAR_TASK` 等标志可以操纵目标应用的任务栈，可能叠加钓鱼界面。

缓解措施：验证传入的 Intent 标志。在清单中使用 `launchMode` 属性控制你的 Activity 如何被启动。

---
## 21.10 更安全的 Intent 匹配（Safer Intent Matching）（Android 17）

两个长期进行的加固工作（hardening efforts）在 Android 17 中汇聚成一个单一解析过程（resolution pass），平台称之为“更安全的 Intent（Safer Intent）”。第一个工作收紧了**显式 Intent（explicit Intent）**可以到达哪些组件；第二个工作允许应用开发者以声明方式将自己的组件纳入这一严格性（strictness）。两者均在 `SaferIntentUtils` 中运行，这是一个钩住 PackageManager 和 ActivityManager 解析过程的辅助类（helper）：

```
frameworks/base/services/core/java/com/android/server/pm/SaferIntentUtils.java
```

该类的 Javadoc 列举了它的四个钩子点：Activity 解析（`ComputerEngine.queryIntentActivitiesInternal` / `ResolveIntentHelper.resolveIntentInternal`）、Service 解析（`Computer.queryIntentServicesInternal`）、静态接收器（static receiver）解析（`ResolveIntentHelper.queryIntentReceiversInternal`）以及运行时接收器（runtime receiver）解析（`ActivityManagerService.broadcastIntentLockedTraced`）。在 PackageManager 产生一个候选 `List<ResolveInfo>` 之后，`SaferIntentUtils` 对其进行后处理，并移除调用者不应被允许命中的条目。

### 21.10.1 两代执行器（Two Enforcement Generations）

`SaferIntentUtils` 提供了同一思路的两种实现，在运行时选择：

| 方法 | 代 | 门控（Gate） |
|--------|-----------|------|
| `enforceIntentFilterMatchingWithAppCompat()` | Android 15 (V) | `ENFORCE_INTENTS_TO_MATCH_INTENT_FILTERS` 变更 ID `161252188` |
| `enforceIntentFilterMatchingWithIntentMatchingFlags()` | Android 17 | `Flags.enableIntentMatchingFlags()` |

当 `enable_intent_matching_flags` 特性标志（feature flag）开启时，调度器会选择更新的路径（`frameworks/base/services/core/java/com/android/server/pm/SaferIntentUtils.java`，大约在第 268 行对 `enforceIntentFilterMatchingWithIntentMatchingFlags` 的调用）。该标志在 `frameworks/base/core/java/android/security/responsible_apis_flags.aconfig` 中声明：

```
// responsible_apis_flags.aconfig
flag {
    name: "enable_intent_matching_flags"
    is_exported: true
    namespace: "permissions"
    is_fixed_read_only: true
    description: "Applies intentMatchingFlags while matching intents to application components"
    bug: "364354494"
}
```

两代实现共享相同的豁免规则：当调用者是系统或 root（`ActivityManager.canAccessUnexportedComponents()`）时，整个检查过程被完全跳过；对每个组件来说，当调用者与目标是同一应用时（`computer.isCallerSameApp()`），检查也会被跳过。这使得应用内导航和系统流量不受影响。

### 21.10.2 两条规则

无论哪一代实现，执行过程都会对每个存活候选应用两条规则，这两条规则都可以在 `enforceIntentFilterMatchingWithIntentMatchingFlags()` 中看到：

1. **显式 Intent 必须实际匹配目标组件的 Intent 过滤器（intent filters）。** 对于每个候选，代码遍历 `comp.getIntents()` 并调用 `IntentResolver.intentMatchesFilter(intentFilter, intent, resolvedType)`。如果没有过滤器匹配，该候选会被丢弃。这弥补了过去的一个缺口：即使 Intent 的 action/data 与任何声明的过滤器都不匹配，通过类名指定组件仍然可以让调用者到达它。

2. **Action 为 null 的 Intent 不匹配任何过滤器。** 缺失的 action 被视为不匹配，除非组件显式地选择重新允许（参见 21.10.3）。

```mermaid
flowchart TD
    A["Resolved candidate list (after normal matching)"] --> B{"Caller system/root?"}
    B -->|Yes| Z["Return list unchanged"]
    B -->|No| C["For each candidate"]
    C --> D{"Caller same app as target?"}
    D -->|Yes| C
    D -->|No| E{"enableIntentMatchingFlags on?"}
    E -->|Yes| F["Read component intentMatchingFlags"]
    E -->|No| G["Use ENFORCE_INTENTS_TO_MATCH_INTENT_FILTERS compat change"]
    F --> H{"Intent matches a declared filter?"}
    G --> H
    H -->|No, or null action not allowed| I["Drop candidate; log UNSAFE_INTENT_EVENT_REPORTED"]
    H -->|Yes| J["Keep candidate"]
    I --> C
    J --> C
```

当检测到不匹配且 `Flags.enforceIntentFilterMatch()` 已启用时，系统还会在 Intent 上标记 `EXTENDED_FLAG_FILTER_MISMATCH`（该标记位将在第 21.11 节中讨论），以便下游代码能够知晓该 Intent 到达了一个它实际上与之并不匹配的组件。每次不匹配和每次空 action 匹配也会通过 `FrameworkStatsLog`（`UNSAFE_INTENT_EVENT_REPORTED`）进行报告，并附带一个布尔值记录本次访问是否实际被阻止，这让平台能够在完全执行之前衡量破坏性（breakage）。

### 21.10.3 intentMatchingFlags 清单属性（Manifest Attribute）

Android 17 这一代的实现从一个新的、针对单个组件的清单属性 `android:intentMatchingFlags` 读取策略。该属性在 `frameworks/base/core/res/res/values/attrs_manifest.xml`（约第 2073 行）中声明，并被 `<activity>`、`<activity-alias>`、`<receiver>`、`<service>` 和 `<provider>` 接收：

```xml
<!-- attrs_manifest.xml -->
<attr name="intentMatchingFlags">
    <flag name="none" value="0x0001" />
    <flag name="enforceIntentFilter" value="0x0002" />
    <flag name="allowNullAction" value="0x0004" />
</attr>
```

这些值映射到 `frameworks/base/core/java/com/android/internal/pm/pkg/component/ParsedMainComponentImpl.java` 中的常量：

| 清单标志 | 常量 | 效果 |
|---------------|----------|--------|
| `none` | `INTENT_MATCHING_FLAGS_NONE` (`1`) | 禁用所有特殊匹配规则；组合时具有优先权 |
| `enforceIntentFilter` | `INTENT_MATCHING_FLAGS_ENFORCE_INTENT_FILTER` (`1 << 1`) | 显式 intents 必须匹配一个过滤器；空 action 的 intents 会被阻止 |
| `allowNullAction` | `INTENT_MATCHING_FLAGS_ALLOW_NULL_ACTION` (`1 << 2`) | 与 `enforceIntentFilter` 一起使用，允许空 action 的 intents 通过 |

读取器通过 `comp.getIntentMatchingFlags()`（`ParsedMainComponentImpl.getIntentMatchingFlags()`，约第 118 行）获取组件的值，并计算两个布尔量：`enforceIntentFilter`（当特性标志设置时默认开启，但当组件声明 `none` 或未包含 `enforceIntentFilter` 时关闭）和 `allowNullAction`。然后，阻止决策很简单：

```java
// SaferIntentUtils.enforceIntentFilterMatchingWithIntentMatchingFlags()
boolean blockIntent = false;
if (enforceIntentFilter) {
    if ((hasNullAction && !allowNullAction) || !intentMatchesComponent) {
        blockIntent = true;
    }
}
```

这为组件提供了三种有用的姿态：严格（`enforceIntentFilter`）、严格但对无 action 的 intent 宽容（`enforceIntentFilter|allowNullAction`，适用于那些仅基于 data 或 category 的旧式过滤器），以及完全放松（`none`）。

### 21.10.4 Intent 防火墙过滤器（Intent Firewall Filters）

Android 17 还通过同一 aconfig 文件中的标志控制，为设备上的 **Intent 防火墙（Intent Firewall）** 扩展了两种新的过滤器类型：

```
// responsible_apis_flags.aconfig
flag { name: "enable_intent_firewall_component_class_filter"  ... bug: "428733109" }
flag { name: "enable_intent_firewall_extra_key_value_filter"  ... bug: "428733109" }
```

组件类（component-class）过滤器允许防火墙规则基于目标组件的类进行匹配，而 extra 键/值（extra-key/value）过滤器允许规则基于 Intent extras 中的特定键/值对进行匹配。这些补充了防火墙已支持的现有 action/category/data 匹配器，并允许设备策略阻止，例如，携带特定敏感 extra 键的 intents，无论其 action 是什么。
## 21.11 Intent 创建者令牌与重定向强化（Android 17）

第 21.9.4 节在较高层面介绍了 `prevent_intent_redirect`。Android 17 将其转化为一个具体的机制，该机制建立在 `Intent` 状态的三个新组成部分之上：一个扩展标志位掩码（extended-flags bitmask）、一条创建者令牌记录（creator-token record）以及一组“嵌套 Intent 键（nested intent keys）”。这三者均存在于：

```
frameworks/base/core/java/android/content/Intent.java
```

### 21.11.1 扩展标志

Intent 携带一个并行的标志字 `mExtendedFlags`（第 8138 行），它与公开的 `mFlags` 不同。定义了三个标志位（大致在第 7999–8013 行）：

| 常量 | 值 | 含义 |
|------|-----|------|
| `EXTENDED_FLAG_FILTER_MISMATCH` | `1 << 0` | 当外部 Intent 与接收组件的过滤器不匹配时由系统设置（参见 21.10.2） |
| `EXTENDED_FLAG_MISSING_CREATOR_OR_INVALID_TOKEN` | `1 << 1` | 此 Intent 的创建者令牌（creator token）缺失或无效 |
| `EXTENDED_FLAG_NESTED_INTENT_KEYS_COLLECTED` | `1 << 2` | `collectExtraIntentKeys()` 已在此 Intent 上运行 |

这些标志对应用来说是不透明的：Javadoc 明确指出它们“通常不由应用代码设置”，而是在解析和打包（parceling）过程中由系统设置。

### 21.11.2 创建者令牌

当 Intent 跨进程边界传递并携带嵌套的 Intent 时，系统会附加一条 `CreatorTokenInfo` 记录（位于约第 12551 行的私有内部类）：

```java
// Intent.java, line ~12551
private static class CreatorTokenInfo {
    private IBinder mCreatorToken;                 // identifies the creator
    private ArraySet<NestedIntentKey> mNestedIntentKeys; // where nested intents live
}
```

该令牌是为创建应用生成的一个 Binder。隐藏的访问器 `setCreatorToken()`、`getCreatorToken()` 和 `removeCreatorTokenInfo()`（大致在第 12623–12650 行）对其进行管理。在 `writeToParcel()` 期间，仅当 `preventIntentRedirect()` 为 `true` 时（大约第 12955 行），令牌才会被序列化，因此关闭该标志的设备无需承担任何打包开销。

关键行为在 `removeLaunchSecurityProtection()`（大约第 12900 行）的 Javadoc 中进行了描述：

```java
// Intent.java
@FlaggedApi(FLAG_PREVENT_INTENT_REDIRECT)
public void removeLaunchSecurityProtection() {
    mExtendedFlags &= ~EXTENDED_FLAG_MISSING_CREATOR_OR_INVALID_TOKEN;
    removeCreatorTokenInfo();
}
```

当外来的嵌入式 Intent 到达且未携带可信的创建者令牌时，系统会将其标记为 `EXTENDED_FLAG_MISSING_CREATOR_OR_INVALID_TOKEN`（这发生在读取路径中，大约第 940 行）。随后在启动时，平台将拒绝执行该 Intent，或拒绝其向原始创建者无法访问的目标授予 URI 访问权限。`removeLaunchSecurityProtection()` 是文档化的退出机制，供真正需要旧有行为的极少数应用使用。

### 21.11.3 收集嵌套 Intent 键

为了高效地检查重定向，系统必须知道哪些 extra 键（以及哪些 ClipData 项）持有 Intent，而无需将整个 extras 的 Bundle 解包。客户端通过 `collectExtraIntentKeys()`（大约第 12658 行）来收集这些键，该方法会为它找到的每个嵌套 Intent 记录一个 `NestedIntentKey`：

```java
// Intent.java, NestedIntentKey types (line ~12561)
NESTED_INTENT_KEY_TYPE_EXTRA_PARCEL        = 1 << 0; // an Intent extra
NESTED_INTENT_KEY_TYPE_EXTRA_PARCEL_ARRAY  = 1 << 1; // an element of an Intent[] extra
NESTED_INTENT_KEY_TYPE_EXTRA_PARCEL_LIST   = 1 << 2; // an element of an Intent list extra
NESTED_INTENT_KEY_TYPE_CLIP_DATA           = 1 << 3; // an Intent inside ClipData items
```

每个键会记录其类型、extra 键字符串以及索引（用于数组/列表/ClipData 情形）。一旦完成收集，Intent 便会被打上 `EXTENDED_FLAG_NESTED_INTENT_KEYS_COLLECTED` 标记，这样这项工作就不会重复执行。系统服务端还有一个兜底方案：如果客户端从未执行过收集，`collectExtraIntentKeys(true)`（大约第 12674 行的 `forceUnparcel` 重载）会在服务端重新收集键，这由 `prevent_intent_redirect_collect_nested_keys_on_server_if_not_collected` 标志控制。

```mermaid
flowchart TD
    A["App A builds Intent with nested Intent in extras"] --> B["collectExtraIntentKeys: record NestedIntentKey for each nested intent"]
    B --> C["System mints creator token for App A; stamps CreatorTokenInfo"]
    C --> D["Intent parceled to App B (token + keys travel with it)"]
    D --> E["App B relaunches the nested Intent"]
    E --> F{"Nested Intent has valid creator token?"}
    F -->|Yes| G["Re-check using App A's identity; allow only what A could do"]
    F -->|No| H["EXTENDED_FLAG_MISSING_CREATOR_OR_INVALID_TOKEN set; block launch / deny URI grant"]
```

### 21.11.4 发布控制标志

重定向防御机制在一组分阶段标志的背后实现，这些标志位于 `frameworks/base/core/java/android/security/responsible_apis_flags.aconfig`，均归属于 Bug `361143368`，以便平台无需更改代码即可调整行为：

| 标志 | 启用时的行为 |
|------|-------------|
| `prevent_intent_redirect` | 主开关；启用令牌标记和检查 |
| `prevent_intent_redirect_abort_or_throw_exception` | 终止启动或在遇到不良重定向时抛出 SecurityException |
| `prevent_intent_redirect_collect_nested_keys_on_server_if_not_collected` | 如果客户端未收集嵌套键，则由服务端进行收集 |
| `prevent_intent_redirect_show_toast` | 当 activity 启动被阻止时显示 Toast |
| `prevent_intent_redirect_throw_exception_if_nested_keys_not_collected` | 如果 Intent 未收集嵌套键则抛出异常 |

这种分阶段的设计允许 Google 先部署令牌管道（仅收集、Toast、指标），然后在了解破坏情况后再切换到硬性强制实施（`abort_or_throw_exception`），这与第 21.10 节中更安全的 Intent 匹配所使用的“先指标后阻断”模式一致。
## 21.12 动手实践

本节提供了动手练习，以使用真实的 AOSP 工具和源代码探索 Intent 系统（Intent system）。

### 练习 21.1：使用 adb 检查 Intent 字段

使用 `adb shell am` 构造并发送 Intent：

```bash
# 构造一个显式 Intent
adb shell am start -n com.android.settings/.Settings

# 发送一个带 action 和数据的隐式 Intent
adb shell am start -a android.intent.action.VIEW -d https://source.android.com

# 添加 extra 并指定 MIME 类型
adb shell am start -a android.intent.action.VIEW \
    -t text/plain -e android.intent.extra.TEXT "Hello AOSP"

# 使用广播
adb shell am broadcast -a com.example.CUSTOM_INTENT \
    --ei priority 10 --ez flag true

# 检查当前 Activity 的 Intent（需要配合 logcat 或在代码中调用）
adb shell dumpsys activity intents | head -50
```

### 练习 21.2：探索 Intent 解析

```bash
# 查看系统已注册的 IntentFilter
adb shell dumpsys package d -f | grep -A10 "IntentFilter"

# 解析一个 Intent 以查看哪个 Activity 会被启动
adb shell cmd package resolve-activity \
    --component com.android.settings \
    -a android.intent.action.VIEW \
    -d https://developer.android.com

# 查询系统中能处理某 action 的所有组件
adb shell cmd package query-activities \
    -a android.intent.action.SENDTO \
    -d "mailto:test@example.com"

# 手动触发包管理器的（PackageManager）解析逻辑
adb shell dumpsys package queries | grep -A5 "QUERY"
```

### 练习 21.3：检查广播队列状态

```bash
# 查看广播队列的当前状态
adb shell dumpsys activity broadcasts

# 查看历史广播记录（需在开发者选项中启用广播监控）
adb shell dumpsys activity broadcast-history

# 重点关注：
# - mBroadcastScheduled: 是否有待处理的广播
# - mParallelBroadcasts: 正在并行分发的广播
# - mOrderedBroadcasts: 等待按序分发的广播
# - enqueueClockTime 与 dispatchClockTime 之间的延迟
```

### 练习 21.4：验证 App Links

```bash
# 查看应用的链接处理策略
adb shell pm get-app-links com.google.samples.apps.nowinandroid

# 验证特定链接的关联关系
adb shell pm verify-app-link \
    com.google.samples.apps.nowinandroid \
    "https://example.com/maps"

# 查看域验证状态
adb shell dumpsys package domain-verification

# 触发一次重新验证
adb shell pm verify-app-links --re-verify com.example.app
```

### 练习 21.5：跟踪源码中的 Intent 解析

沿以下解析路径浏览源代码：

1. 从 `Context.startActivity()` 开始：
   *文件路径（File path）*: `frameworks/base/core/java/android/app/ContextImpl.java`
   *方法（Method）*: `startActivity(Intent intent, Bundle options)`

2. 跟随到 `Instrumentation.execStartActivity()`：
   *文件*: `frameworks/base/core/java/android/app/Instrumentation.java`
   *方法*: `execStartActivity(Context, IBinder, ...)`

3. 跨 Binder 边界进入 `ActivityTaskManagerService`：
   *文件*: `frameworks/base/services/core/java/com/android/server/wm/ActivityTaskManagerService.java`
   *方法*: `startActivity(IApplicationThread, Intent, ...)`

4. 解析在 PackageManager 中完成：
   *文件*: `frameworks/base/services/core/java/com/android/server/pm/PackageManagerService.java`
   *方法*: `resolveIntent(Intent, String, int, int)`

5. 组件匹配发生在：
   *文件*: `frameworks/base/services/core/java/com/android/server/pm/ComputerEngine.java`
   *方法*: `findMatchingComponents(...)`

6. IntentFilter 匹配：
   *文件*: `frameworks/base/core/java/android/content/IntentFilter.java`
   *方法*: `match(String, String, String, Uri, Set<String>, String, boolean)`

### 练习 21.6：PendingIntent 检查

```bash
# 通过 ActivityManager 查看活跃的 PendingIntent 记录
adb shell dumpsys activity services | grep -A20 "PendingIntent"

# 查看 AlarmManager 持有的 PendingIntent
adb shell dumpsys alarm | grep -A5 "PendingIntent"

# 搜索通知中的 PendingIntent
adb shell dumpsys notification | grep -A10 "contentIntent"

# 使用 dumpsys 验证 PendingIntent 的相等性（检查它们是否指向相同的底层 Token）
adb shell dumpsys activity intents | grep "PendingIntentRecord"
```

### 练习 21.7：跨 Profile Intent 转发

```bash
# 在工作资料（Work Profile）中发送 Intent（如果存在）
adb shell am start --user 10 -n com.example.app/.MainActivity

# 检查跨 Profile Intent 的解析情况
adb shell cmd cross-profile-apps get-cross-profile-intent-filters

# 通过 logcat 观察跨 Profile 转发的日志
adb logcat -s "CrossProfileApps" "CrossProfileIntentFilter"
```

### 练习 21.8：构建一个自定义 Intent 过滤器测试器

创建一个最简应用，用来练习 IntentFilter 匹配算法：

```java
// MainActivity.java
public class MainActivity extends Activity {
    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        
        Intent intent = getIntent();
        IntentFilter filter = new IntentFilter();
        filter.addAction("android.intent.action.VIEW");
        filter.addCategory(Intent.CATEGORY_DEFAULT);
        filter.addDataScheme("https");
        filter.addDataAuthority("example.com", null);
        
        // 测试匹配
        int matchResult = filter.match(
            getContentResolver(),
            intent,
            false,
            TAG
        );
        
        Log.i(TAG, "Match result: " + matchResult);
        Log.i(TAG, "Match category: " + filter.matchCategories(
            intent.getCategories()));
    }
}
```

在 `AndroidManifest.xml` 中注册相应的 `<intent-filter>`，然后运行并验证打印的匹配结果。

### 练习 21.9：审计受保护的广播（Protected Broadcast）

```bash
# 查看系统中所有受保护的广播
adb shell dumpsys alarm | grep -A10 "Protected"

# 列出具有 "signature" 权限级别的广播
adb shell cmd package dump-permissions | grep "protected-broadcast"

# 检查哪些应用注册了对受保护广播的监听
adb shell dumpsys package r | grep -B5 "protected-broadcast"

# 验证你的广播接收器是否已正确声明受保护权限
adb shell dumpsys package com.example.app | grep -A10 "receiver"
```

### 练习 21.10：检测 Intent 重定向漏洞

检查应用是否存在潜在的 Intent 重定向漏洞：

```bash
# 提取应用中的 Intent 使用情况
aapt dump xmltree app-debug.apk AndroidManifest.xml | grep -E "intent-filter|exported"

# 反编译 APK 并搜索意图重定向模式
dexdump classes.dex | grep -A5 "getIntent"

# 使用 apktool 检查 AndroidManifest.xml 中的组件导出情况
apktool d app-debug.apk -o app-debug
grep -r "android:exported" app-debug/
```

使用以下命令在代码库中搜索潜在漏洞：

```bash
# 寻找接收 Intent 后又启动其他 Activity 的模式
grep -r "getIntent\|getParcelableExtra" --include="*.java" | \
  grep -v "test" | \
  grep "startActivity\|sendBroadcast"

# 查找组件导出但未设置权限保护的情况
grep -r "exported=\"true\"" --include="*.xml" | grep -v "permission"
```

### 练习 21.11：监控广播分发耗时

使用 `dumpsys activity broadcasts` 的输出分析分发耗时：

```bash
# 打印完整的广播分发历史
adb shell dumpsys activity broadcast-history

# 查找关键时间字段
#   enqueueClockTime: 入队时间
#   dispatchClockTime: 分发时间
#   finishClockTime: 完成时间
#   receiverTime: 每个接收器的处理时间
```

解析输出以计算：

- 队列等待时间 = dispatchClockTime - enqueueClockTime
- 总交付时间 = finishClockTime - enqueueClockTime
- 每个接收器耗时 = terminalTime[i] - scheduledTime[i]

### 练习 21.12：IntentFilter 匹配质量分析

编写一个测试来展示匹配质量（Match Quality）的层次结构：

```java
@Test
public void testMatchQualityHierarchy() {
    IntentFilter filter = new IntentFilter();
    filter.addAction("android.intent.action.VIEW");
    filter.addCategory(Intent.CATEGORY_DEFAULT);
    filter.addDataScheme("https");
    filter.addDataAuthority("*.example.com", "8080");
    filter.addDataPath("/path", PatternMatcher.PATTERN_LITERAL);
    filter.addDataType("text/html");
    
    // 精确匹配：相同的 action、host、port、path、type
    Intent exact = new Intent("android.intent.action.VIEW",
        Uri.parse("https://sub.example.com:8080/path"));
    exact.addCategory(Intent.CATEGORY_DEFAULT);
    exact.setType("text/html");
    
    // 部分匹配：仅 scheme 和 host，无 port/path
    Intent partial = new Intent("android.intent.action.VIEW",
        Uri.parse("https://other.example.com"));
    partial.addCategory(Intent.CATEGORY_DEFAULT);
    
    int matchExact = filter.match(getContentResolver(), exact, false, "test");
    int matchPartial = filter.match(getContentResolver(), partial, false, "test");
    
    assertTrue("Exact match should have positive result", matchExact > 0);
    // 验证精确匹配的优先级更高
    assertTrue(matchExact > matchPartial);
}
```

### 练习 21.13：调试 PendingIntent 等效性

演示 PendingIntent 的一个常见错误：extras 不影响其身份标识（Identity）。

```java
// 演示：即使 extras 不同，PendingIntent 也可能被视为相同
Intent intent1 = new Intent(context, TargetActivity.class);
intent1.putExtra("key", "value1");
PendingIntent pi1 = PendingIntent.getActivity(
    context, 0, intent1, PendingIntent.FLAG_IMMUTABLE);

Intent intent2 = new Intent(context, TargetActivity.class);
intent2.putExtra("key", "value2");
PendingIntent pi2 = PendingIntent.getActivity(
    context, 0, intent2, PendingIntent.FLAG_IMMUTABLE);

// pi1 和 pi2 实际上是相同的 PendingIntent，因为它们指向
// 相同的组件，且具有相同的 requestCode。
// 新的 extras 会被忽略，除非使用 FLAG_UPDATE_CURRENT。
assertEquals(pi1, pi2);

// 要修复这个问题，请使用唯一的 requestCode 或 FLAG_UPDATE_CURRENT。
PendingIntent pi3 = PendingIntent.getActivity(
    context, 1, intent2, PendingIntent.FLAG_IMMUTABLE);
assertNotEquals(pi1, pi3);
```

### 练习 21.14：阅读 Intent 源代码

在 AOSP 源码中浏览以下关键方法，跟踪数据流：

```text
Intent.java:
- parseIntent()：解析从 URI 或字符串构造 Intent
- writeToParcel() / readFromParcel()：序列化与反序列化
- filterEquals()：用于 PendingIntent 身份比较的相等性判断
- resolveType()：获取解析后的 MIME 类型
- toUri() / toInsecureString()：将 Intent 转换为 URI/字符串

IntentFilter.java:
- match()：核心匹配逻辑
- matchCategories()：类别匹配
- matchData()：数据匹配（URI、MIME 类型）
- matchDataAuthority()：主机/端口匹配
```

### 练习 21.15：构建一个广播分发监控器

创建一个诊断工具，用于监控广播分发：

```java
public class BroadcastMonitor extends BroadcastReceiver {
    private static final Map<String, Long> mEnqueueTimes = new ConcurrentHashMap<>();
    
    @Override
    public void onReceive(Context context, Intent intent) {
        long deliveryTime = System.currentTimeMillis();
        String broadcastId = intent.getStringExtra("android.intent.extra.BROADCAST_ID");
        
        if (broadcastId != null) {
            Long enqueueTime = mEnqueueTimes.remove(broadcastId);
            if (enqueueTime != null) {
                long delay = deliveryTime - enqueueTime;
                Log.i("BroadcastMonitor", 
                    "Broadcast " + broadcastId + " delivered in " + delay + "ms");
                
                // 将指标上报到 StatsD 或本地文件
                reportMetric(broadcastId, delay);
            }
        }
    }
    
    // 通过 adb shell dumpsys 暴露当前统计信息
    public void dump(FileDescriptor fd, PrintWriter writer, String[] args) {
        writer.println("Broadcast delivery statistics:");
        writer.println("Pending broadcasts: " + mEnqueueTimes.size());
    }
}
```

### 练习 21.16：验证导出组件的安全性

审计项目，查找潜在不安全的导出组件：

```bash
# 从 APK 中提取组件声明
aapt dump xmltree app-debug.apk AndroidManifest.xml | \
  grep -E "E: activity|E: service|E: receiver|E: provider" | \
  grep -E "android:exported.*true|android:exported.*1"

# 或者使用 apkanalyzer
apkanalyzer manifest print --exported app-debug.apk

# 列出所有导出组件及其权限
apkanalyzer manifest list-components --exported-only app-debug.apk
```

对于每个找到的导出组件，验证：

1. 它真的需要被导出吗？
2. 是否受到权限保护？
3. 是否会对传入的 Intent 数据进行校验？
4. 攻击者通过调用它会不会造成危害？
## 摘要

### 架构概览

```mermaid
flowchart TD
    subgraph "Application Layer"
        A1[startActivity]
        A2[sendBroadcast]
        A3[startService / bindService]
        A4[ContentResolver.query]
    end

    subgraph "Framework Layer"
        B1[Intent Object]
        B2[PendingIntent Token]
        B3[IntentFilter Matching]
    end

    subgraph "System Server"
        C1[ActivityTaskManagerService]
        C2[ActivityManagerService / BroadcastQueue]
        C3[PackageManagerService / ComponentResolver]
        C4[DomainVerificationManager]
    end

    subgraph "Resolution Infrastructure"
        D1[ComponentResolverBase]
        D2[ActivityIntentResolver]
        D3[ReceiverIntentResolver]
        D4[ServiceIntentResolver]
        D5[CrossProfileIntentResolverEngine]
    end

    A1 --> B1 --> C1
    A2 --> B1 --> C2
    A3 --> B1 --> C1
    A4 --> B1 --> C3

    C1 --> C3
    C2 --> C3
    C3 --> D1
    D1 --> D2
    D1 --> D3
    D1 --> D4
    D1 --> D5

    B2 --> C2
    B3 --> D1
    C3 --> C4
```

### 核心要点

Intent（意图）系统是 Android 的通用消息传递架构。本章追溯了完整的生命周期：从 Intent 对象的字段定义，到 `ComponentResolverBase` 中的解析算法，再到 `BroadcastQueue` 与 `BroadcastProcessQueue` 中的广播投递系统、PendingIntent（待定意图）令牌体系、App Links（应用链接）域名验证、跨资料转发，以及保护这一切的安全机制。

重点分析的源码文件：

| 文件 | 用途 |
|------|------|
| `frameworks/base/core/java/android/content/Intent.java` | Intent 类（约 1.2 万行） |
| `frameworks/base/core/java/android/content/IntentFilter.java` | 过滤器匹配 |
| `frameworks/base/core/java/android/app/PendingIntent.java` | 延迟执行的 Intent 令牌 |
| `frameworks/base/core/java/android/content/pm/ResolveInfo.java` | 解析结果 |
| `frameworks/base/services/core/java/com/android/server/am/BroadcastQueue.java` | 广播投递 |
| `frameworks/base/services/core/java/com/android/server/am/BroadcastRecord.java` | 广播状态 |
| `frameworks/base/services/core/java/com/android/server/am/BroadcastProcessQueue.java` | 每进程队列 |
| `frameworks/base/services/core/java/com/android/server/pm/resolution/ComponentResolverBase.java` | 组件解析 |
| `frameworks/base/services/core/java/com/android/server/pm/CrossProfileIntentFilter.java` | 跨资料路由 |
| `frameworks/base/services/core/java/com/android/server/pm/SaferIntentUtils.java` | Safer Intent 匹配强制实施（Android 17） |
| `frameworks/base/core/java/android/security/responsible_apis_flags.aconfig` | Intent 匹配与重定向拦截相关的功能特性开关 |

解析算法依次执行三项测试——action（动作）、data（数据）和 category（类别）——每一项都必须通过。匹配质量层级（EMPTY < SCHEME < HOST < PORT < PATH < SSP < TYPE）决定了当多个过滤器同时匹配时，哪个组件最终胜出。现代广播系统采用每进程队列，并具备投递状态跟踪、为已缓存进程进行延迟投递以及基于分类的优先级调度等机制。PendingIntent 通过系统管理的令牌来委托执行权限，自 Android 12 起强制声明可变性（mutability），自 Android 14 起，可变 PendingIntent 必须显式指定组件。Android 17 在此基础上叠加了 Safer Intent 匹配：`SaferIntentUtils` 会丢弃那些显式 Intent 实际上并未真正匹配的已解析组件（由新增的 `intentMatchingFlags` 清单属性驱动），并引入了一套创建者令牌（creator-token）体系，在重新启动嵌套 Intent 时，通过重新校验原始创建者的身份来阻断 Intent 重定向攻击。

### Intent 系统重大变更版本历史

| Android 版本 | API | 重大变更 |
|--------------|-----|----------|
| 1.0 | 1 | 最初的 Intent 系统 |
| 3.0 (Honeycomb) | 11 | 通过 Intent 传递 Fragment 参数 |
| 4.1 (Jelly Bean) | 16 | Intent.setSelector() |
| 5.0 (Lollipop) | 21 | 粘性广播（Sticky broadcasts）被弃用 |
| 6.0 (Marshmallow) | 23 | App Links（自动验证）、运行时权限 |
| 7.0 (Nougat) | 24 | FileUriExposedException、移除部分隐式广播 |
| 8.0 (Oreo) | 26 | 对清单注册的接收器限制隐式广播 |
| 10 (Q) | 29 | Intent.setIdentifier() |
| 11 (R) | 30 | 软件包可见性过滤 |
| 12 (S) | 31 | PendingIntent 必须声明可变性，组件必须声明 exported |
| 13 (T) | 33 | 类型安全的 getParcelableExtra、注册接收器导出标志 |
| 14 (U) | 34 | 禁止可变隐式 PendingIntent |
| 15 (V) | 35 | 空 action 的 Intent 被拦截、`ENFORCE_INTENTS_TO_MATCH_INTENT_FILTERS`（AppCompat 代） |
| 16 | 36 | UriRelativeFilterGroup 查询/片段匹配 API |
| 17 | 37 | `intentMatchingFlags` 清单属性、IntentMatchingFlags 强制实施代、创建者令牌加固 Intent 重定向、Intent Firewall 组件类与 extra 键值对过滤 |

### 设计原则

Intent 系统体现了几项基本的 Android 设计原则：

1. **延迟绑定（Late binding）**：组件在运行时连接，而非编译期。应用无需知晓安装了哪些其他应用即可与之通信。

2. **组件复用**：任意应用都可以通过隐式 Intent 使用其他应用提供的功能，无需直接的代码依赖。

3. **默认安全**：从较新的 Android 版本开始，组件默认不导出（exported），PendingIntent 必须声明可变性，并且针对清单接收器的隐式广播受到限制。

4. **用户选择**：当有多个应用可以处理某个 Intent 时，由用户决定。系统绝不会静默地将 Intent 路由到某个可能恶意的处理应用。

5. **可验证的信任**：App Links 使用 Digital Asset Links（数字资产链接）在应用与 Web 域名之间建立经过验证的关系，用密码学验证替代用户信任。

贯穿始终的核心主题：Intent 系统在开放性（任何应用均可参与 Intent 解析）与安全性（显式组件、受保护的广播、权限检查、软件包可见性以及重定向防护）之间取得平衡。理解这一平衡的双方，对于构建健壮的 Android 应用以及参与框架本身的工作至关重要。