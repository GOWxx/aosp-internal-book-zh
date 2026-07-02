# 第50章：设置应用（Settings App）

设置应用是用于配置 Android 设备的主要用户界面。表面上它是一个单一的整体应用，实际上是一个精心分层的系统，由活动（Activity）、碎片（Fragment）、偏好控制器（Preference Controller）、内容提供者（Content Provider）和搜索索引器（Search Indexer）组成，所有这些组件共同协作，以可发现、可搜索和可扩展的方式呈现数百个可配置选项。本章剖析了 `packages/apps/Settings/` 及其配套服务 `frameworks/base/packages/SettingsProvider/` 的架构，从主页仪表板一直追溯到支持 `Settings.System`、`Settings.Secure` 和 `Settings.Global` 的持久化键值存储（Key-Value Store）。

---
## 50.1 Settings Architecture

### 50.1.1 目录结构

设置（Settings）应用的源代码树位于 `packages/apps/Settings/`。其顶层包含标准的 Android 项目文件：

```
packages/apps/Settings/
  Android.bp              # Soong build definition
  AndroidManifest.xml     # 200+ activity declarations
  res/                    # Layouts, drawables, XML preference screens
  res-export/             # Resources exported to other modules
  res-product/            # Product-overlay resources
  src/                    # Java/Kotlin sources
  tests/                  # Robolectric and instrumentation tests
  proguard.flags          # R8 keep rules
```

`src/com/android/settings/` 目录按功能包组织，与用户看到的顶层类别相对应：

| 包名 | 用途 |
|------|------|
| `homepage/` | 主页 Activity、TopLevelSettings、上下文卡片 |
| `dashboard/` | DashboardFragment、CategoryManager、磁贴注入 |
| `core/` | SettingsBaseActivity、BasePreferenceController、SubSettingLauncher |
| `development/` | 开发者选项——100 多个偏好控制器 |
| `search/` | 搜索索引基础设施 |
| `network/` | Wi-Fi、移动网络、网络共享 |
| `connecteddevice/` | 蓝牙、NFC、USB |
| `display/` | 亮度、深色主题、显示大小 |
| `sound/` | 音量、铃声、勿扰 |
| `security/` | 屏幕锁定、加密、生物识别 |
| `privacy/` | 权限管理器、安全中心 |
| `fuelgauge/` | 电池统计与省电模式 |
| `applications/` | 应用信息、默认应用、特殊权限 |
| `system/` | 语言、日期/时间、重置 |
| `deviceinfo/` | 关于手机、版本号、IMEI |
| `accessibility/` | TalkBack、放大、字幕 |
| `accounts/` | 账户同步、添加账户 |
| `notification/` | 通知渠道、勿扰模式 |
| `privatespace/` | 私人空间设置与管理 |
| `supervision/` | 监督面板、PIN 管理、内容过滤器 |
| `appfunctions/` | 将设置暴露给设备端代理的设备状态 AppFunction 服务 |
| `activityembedding/` | 大屏双窗格布局 |
| `widget/` | 自定义偏好控件 |
| `slices/` | 设置 Slices 提供者 |
| `overlay/` | 用于 OEM 定制的 FeatureFactory |
| `spa/` | 设置页面架构（基于 Compose 的 UI，先于 Catalyst） |

在 Android 17 中，Activity/Fragment、Dashboard 磁贴和 SPA Compose 堆栈之上加入了第四个表示层：**Catalyst**，这是一种声明式的 `*Screen.kt` 偏好模型，使用 `@ProvidePreferenceScreen` 注解。大约有 230 个屏幕已迁移至此，相同元数据也支撑着新的 AppFunctions「设备状态」表面，使设备端代理能够读取和驱动设置（参见 §50.14）。

整个源代码树包含超过 1000 个 Java/Kotlin 文件——使设置应用成为 AOSP 中最大的应用之一。

### 50.1.2 类层次结构概览

下图展示了从 Android 框架的 `FragmentActivity` 一直到具体设置页面（如主页的 `TopLevelSettings` 或开发者选项的 `DevelopmentSettingsDashboardFragment`）的继承链：

```mermaid
classDiagram
    class FragmentActivity {
        +onCreate(Bundle)
    }
    class SettingsBaseActivity {
        #CategoryMixin mCategoryMixin
        #CollapsingToolbarLayout mCollapsingToolbarLayout
        +setTileEnabled(ComponentName, boolean)
        +setTitle(CharSequence)
    }
    class SettingsActivity {
        +EXTRA_SHOW_FRAGMENT
        +EXTRA_SHOW_FRAGMENT_ARGUMENTS
        -DashboardFeatureProvider mDashboardFeatureProvider
        +getSwitchBar()
        +launchSettingFragment(String, Intent)
        #switchToFragment(String, Bundle, boolean, int, CharSequence)
        #isValidFragment(String)
    }
    class Settings {
        <<top-level activity>>
    }
    class SubSettings {
        <<sub-page host>>
    }
    class SettingsPreferenceFragment {
        +getMetricsCategory()
        +getPreferenceScreenResId()
    }
    class DashboardFragment {
        #mPreferenceControllers : Map
        +getCategoryKey()
        +refreshDashboardTiles(String)
        +createPreferenceControllers(Context)
        +use(Class~T~) T
    }
    class TopLevelSettings {
        +SEARCH_INDEX_DATA_PROVIDER
    }
    class DevelopmentSettingsDashboardFragment {
        +onCheckedChanged()
    }
    class RestrictedDashboardFragment {
        +setIfOnlyAvailableForAdmins(boolean)
    }

    FragmentActivity <|-- SettingsBaseActivity
    SettingsBaseActivity <|-- SettingsActivity
    SettingsActivity <|-- Settings
    SettingsActivity <|-- SubSettings
    SettingsPreferenceFragment <|-- DashboardFragment
    DashboardFragment <|-- TopLevelSettings
    DashboardFragment <|-- RestrictedDashboardFragment
    RestrictedDashboardFragment <|-- DevelopmentSettingsDashboardFragment
```

**源文件**：`packages/apps/Settings/src/com/android/settings/SettingsActivity.java`

### 50.1.3 SettingsBaseActivity —— 基础

设置应用中的每个页面（主页除外）都由 `SettingsBaseActivity` 的子类承载。该类定义于 `packages/apps/Settings/src/com/android/settings/core/SettingsBaseActivity.java`，在 `onCreate()` 中执行几项关键设置任务：

1. **无边距布局**：调用 `Utils.setupEdgeToEdge(this)` 启用沉浸式窗口内边距。

2. **工具栏充气**：根据当前主题选择 Material 3 的可折叠工具栏或传统可折叠工具栏：

    ```java
    // SettingsBaseActivity.java
    int resId = SettingsThemeHelper.isExpressiveTheme(getApplicationContext())
            ? EXPRESSIVE_LAYOUT_ID : COLLAPSING_LAYOUT_ID;
    super.setContentView(resId);
    ```

3. **CategoryMixin**：初始化 `CategoryMixin`，它在 Activity 生命周期中管理仪表板类别变更通知。

4. **覆盖层保护**：将 `HideNonSystemOverlayMixin` 添加到生命周期中，以阻止非系统覆盖层捕获敏感设置。

5. **磁贴启用/禁用**：暴露 `setTileEnabled(ComponentName, boolean)` 方法，用于根据硬件能力动态显示/隐藏功能磁贴。

### 50.1.4 SettingsActivity —— Fragment 宿主

`SettingsActivity` 继承自 `SettingsBaseActivity`，充当所有设置 Fragment 的容器 Activity。其关键职责包括：

**通过 Intent 附加信息进行 Fragment 路由**：

```java
// SettingsActivity.java, lines 98-111
public static final String EXTRA_SHOW_FRAGMENT = ":settings:show_fragment";
public static final String EXTRA_SHOW_FRAGMENT_ARGUMENTS = ":settings:show_fragment_args";
public static final String EXTRA_FRAGMENT_ARG_KEY = ":settings:fragment_args_key";
```

当另一个应用（或设置自身）启动某个具体设置页面时，它将完整的 Fragment 类名放入 `EXTRA_SHOW_FRAGMENT` 中。`SettingsActivity` 随后根据 `SettingsGateway.ENTRY_FRAGMENTS` 中的白名单验证该 Fragment，并实例化它：

```java
// SettingsActivity.java
void launchSettingFragment(String initialFragmentName, Intent intent) {
    if (initialFragmentName != null) {
        // ...
        switchToFragment(initialFragmentName, initialArguments, true,
                mInitialTitleResId, mInitialTitle);
    } else {
        switchToFragment(TopLevelSettings.class.getName(), null, false,
                mInitialTitleResId, mInitialTitle);
    }
}
```

**安全验证** —— `isValidFragment()` 方法检查 Fragment 名称是否在 `SettingsGateway.ENTRY_FRAGMENTS` 数组中：

```java
// SettingsActivity.java
protected boolean isValidFragment(String fragmentName) {
    for (int i = 0; i < SettingsGateway.ENTRY_FRAGMENTS.length; i++) {
        if (SettingsGateway.ENTRY_FRAGMENTS[i].equals(fragmentName)) return true;
    }
    return false;
}
```

这是 Android 4.4（KitKat）引入的安全措施，防止恶意应用通过 Intent 附加信息注入任意 Fragment。

**源文件**：`packages/apps/Settings/src/com/android/settings/core/gateway/SettingsGateway.java`

`SettingsGateway.ENTRY_FRAGMENTS` 数组包含超过 150 个 Fragment 类名——每个允许在 `SettingsActivity` 中承载的 Fragment 都包含在内。

### 50.1.5 Settings.java 存根类

文件 `packages/apps/Settings/src/com/android/settings/Settings.java` 包含一种特殊的模式：它定义了超过 150 个公共静态内部类，每个都继承自 `SettingsActivity`，且主体为空：

```java
// Settings.java
public static class BluetoothSettingsActivity extends SettingsActivity { /* empty */ }
public static class WifiSettingsActivity extends SettingsActivity { /* empty */ }
public static class DevelopmentSettingsActivity extends SettingsActivity { /* empty */ }
public static class DisplaySettingsActivity extends SettingsActivity { /* empty */ }
// ... 150+ more
```

每个内部类都在 `AndroidManifest.xml` 中声明为一个独立的 `<activity>`，并通过元数据指定要显示的 Fragment。这种模式允许每个设置页面拥有自己的 `Intent` 动作和 `ComponentName`，同时共享同一个 Activity 实现。`SettingsActivity` 中的 `getStartingFragmentClass()` 方法从元数据解析 Fragment 类：

```java
// SettingsActivity.java
private void getMetaData() {
    ActivityInfo ai = getPackageManager().getActivityInfo(getComponentName(),
            PackageManager.GET_META_DATA);
    if (ai == null || ai.metaData == null) return;
    mFragmentClass = ai.metaData.getString(META_DATA_KEY_FRAGMENT_CLASS);
    mHighlightMenuKey = ai.metaData.getString(META_DATA_KEY_HIGHLIGHT_MENU_KEY);
}
```

`Settings.java` 中的某些内部类包含非平凡逻辑。例如，`SecurityDashboardActivity` 在 SafetyCenter 启用时重定向到它；`MobileNetworkActivity` 处理 SIM 订阅的 Intent 转换。

### 50.1.6 SettingsPreferenceFragment 与 PreferenceControllers

`SettingsPreferenceFragment` 是所有显示 `PreferenceScreen` 的 Fragment 的基类。它提供：

- 通过 `getMetricsCategory()` 报告指标
- 通过 `getHelpResource()` 支持帮助链接
- 支持深度链接偏好的高亮

偏好控制器（PreferenceController）模式是管理单个设置项的主要机制。每个控制器：

1. 继承自 `BasePreferenceController`（针对 XML 声明的控制器）或 `AbstractPreferenceController`（针对代码声明的控制器）
2. 通过 `getAvailabilityStatus()` 声明**可用状态**
3. 通过 `updateState(Preference)` 管理状态更新
4. 通过 `handlePreferenceTreeClick(Preference)` 处理点击事件

```java
// BasePreferenceController.java -- availability constants
public static final int AVAILABLE = 0;
public static final int AVAILABLE_UNSEARCHABLE = 1;
public static final int CONDITIONALLY_UNAVAILABLE = 2;
public static final int UNSUPPORTED_ON_DEVICE = 3;
public static final int DISABLED_FOR_USER = 4;
public static final int DISABLED_DEPENDENT_SETTING = 5;
```

控制器可以在 XML 中使用 `settings:controller` 属性声明：

```xml
<SwitchPreferenceCompat
    android:key="wifi_calling"
    android:title="@string/wifi_calling_title"
    settings:controller="com.android.settings.wifi.calling.WifiCallingPreferenceController"/>
```

在 Fragment 创建时，`PreferenceControllerListHelper.getPreferenceControllersFromXml()` 解析 XML 并通过反射实例化每个控制器。

### 50.1.7 SubSettingLauncher

设置页面不直接创建原始 Intent，而是使用 `SubSettingLauncher` 导航到子页面。该构建器类在创建 Intent 之前设置 Fragment 名称、参数、指标类别、标题和用户句柄：

```java
new SubSettingLauncher(getContext())
    .setDestination(AdbWirelessDebuggingFragment.class.getName())
    .setSourceMetricsCategory(SettingsEnums.SETTINGS_ADB_WIRELESS)
    .launch();
```

### 50.1.8 生命周期流程

加载设置页面的完整生命周期如下：

```mermaid
sequenceDiagram
    participant User
    participant SettingsActivity
    participant SettingsGateway
    participant DashboardFragment
    participant PreferenceController
    participant PreferenceScreen

    User->>SettingsActivity: startActivity(Intent)
    SettingsActivity->>SettingsActivity: getMetaData() -- resolve fragment class
    SettingsActivity->>SettingsGateway: isValidFragment(fragmentName)
    SettingsGateway-->>SettingsActivity: true
    SettingsActivity->>DashboardFragment: switchToFragment()
    DashboardFragment->>DashboardFragment: onAttach() -- create controllers
    DashboardFragment->>PreferenceController: createInstance() via reflection
    DashboardFragment->>DashboardFragment: onCreatePreferences()
    DashboardFragment->>PreferenceScreen: addPreferencesFromResource(xmlResId)
    DashboardFragment->>PreferenceController: displayPreference(screen)
    DashboardFragment->>DashboardFragment: refreshDashboardTiles()
    DashboardFragment->>DashboardFragment: updatePreferenceStates()
    DashboardFragment->>PreferenceController: updateState(preference)
    PreferenceController-->>PreferenceScreen: set summary, enabled, visible
    PreferenceScreen-->>User: Rendered preference list
```

---
## 50.2 仪表盘（Dashboard）与类别（Categories）

### 50.2.1 什么是仪表盘？

在设置（Settings）术语中，"仪表盘"是一个 `PreferenceScreen`，它将两种偏好项来源合并在一起：

1. **静态偏好（Static preferences）**——在 XML 资源文件（例如 `res/xml/top_level_settings.xml`）中定义。
2. **动态磁贴（Dynamic tiles）**——在运行时由其他应用或系统组件注入，这些组件声明了匹配的 `<intent-filter>` 类别。

`DashboardFragment` 是负责协调此合并过程的抽象基类。

**源文件**：`packages/apps/Settings/src/com/android/settings/dashboard/DashboardFragment.java`

### 50.2.2 DashboardFragment 内部机制

`DashboardFragment` 类继承自 `SettingsPreferenceFragment` 并实现了多个接口：

```java
public abstract class DashboardFragment extends SettingsPreferenceFragment
        implements CategoryListener, Indexable,
        PreferenceGroup.OnExpandButtonClickListener,
        BasePreferenceController.UiBlockListener {
```

其核心数据结构如下：

| 字段 | 类型 | 用途 |
|-------|------|---------|
| `mPreferenceControllers` | `Map<Class, List<AbstractPreferenceController>>` | 所有控制器，按类索引 |
| `mControllers` | `List<AbstractPreferenceController>` | 所有控制器的扁平列表 |
| `mDashboardTilePrefKeys` | `ArrayMap<String, List<DynamicDataObserver>>` | 注入磁贴的键及其数据观察者 |
| `mBlockerController` | `UiBlockerController` | 协调异步 UI 阻塞控制器 |

关键生命周期方法：

**`onAttach(Context)`**——从两个来源创建偏好控制器：

```java
// DashboardFragment.java
@Override
public void onAttach(Context context) {
    super.onAttach(context);
    // Load controllers from code (subclass override)
    final List<AbstractPreferenceController> controllersFromCode =
            createPreferenceControllers(context);
    // Load controllers from XML definition
    final List<BasePreferenceController> controllersFromXml =
            PreferenceControllerListHelper.getPreferenceControllersFromXml(
                context, getPreferenceScreenResId());
    // Filter duplicates
    final List<BasePreferenceController> uniqueControllerFromXml =
            PreferenceControllerListHelper.filterControllers(
                controllersFromXml, controllersFromCode);
    // Wire up with lifecycle
    uniqueControllerFromXml.forEach(controller -> {
        if (controller instanceof LifecycleObserver) {
            lifecycle.addObserver((LifecycleObserver) controller);
        }
    });
}
```

**`onCreatePreferences()`**——加载 XML 偏好屏幕并执行初始显示：

```java
@Override
public void onCreatePreferences(Bundle savedInstanceState, String rootKey) {
    checkUiBlocker(mControllers);
    refreshAllPreferences(getLogTag());
}
```

**`refreshDashboardTiles()`**——向 `DashboardFeatureProvider` 查询与片段类别键匹配的磁贴，并将它们添加、更新或从 `PreferenceScreen` 中移除。

### 50.2.3 类别键（Category Keys）与注册表（Registry）

每个仪表盘片段通过 `DashboardFragmentRegistry.PARENT_TO_CATEGORY_KEY_MAP` 关联一个**类别键**：

```java
// DashboardFragmentRegistry.java
static {
    PARENT_TO_CATEGORY_KEY_MAP = new ArrayMap<>();
    PARENT_TO_CATEGORY_KEY_MAP.put(
        TopLevelSettings.class.getName(), CategoryKey.CATEGORY_HOMEPAGE);
    PARENT_TO_CATEGORY_KEY_MAP.put(
        NetworkDashboardFragment.class.getName(), CategoryKey.CATEGORY_NETWORK);
    PARENT_TO_CATEGORY_KEY_MAP.put(
        ConnectedDeviceDashboardFragment.class.getName(), CategoryKey.CATEGORY_CONNECT);
    PARENT_TO_CATEGORY_KEY_MAP.put(
        DevelopmentSettingsDashboardFragment.class.getName(),
        CategoryKey.CATEGORY_SYSTEM_DEVELOPMENT);
    // ... 30+ mappings
}
```

**源文件**：`packages/apps/Settings/src/com/android/settings/dashboard/DashboardFragmentRegistry.java`

设置主页面的完整类别键集合包括：

| 类别键 | 宿主片段（Host Fragment） | 仪表盘页面（Dashboard Page） |
|-------------|---------------|----------------|
| `CATEGORY_HOMEPAGE` | `TopLevelSettings` | 主设置界面 |
| `CATEGORY_NETWORK` | `NetworkDashboardFragment` | 网络与互联网 |
| `CATEGORY_CONNECT` | `ConnectedDeviceDashboardFragment` | 已连接设备 |
| `CATEGORY_APPS` | `AppDashboardFragment` | 应用 |
| `CATEGORY_BATTERY` | `PowerUsageSummary` | 电池 |
| `CATEGORY_DISPLAY` | `DisplaySettings` | 显示 |
| `CATEGORY_SOUND` | `SoundSettings` | 声音与振动 |
| `CATEGORY_STORAGE` | `StorageDashboardFragment` | 存储 |
| `CATEGORY_SECURITY` | `SecuritySettings` | 安全 |
| `CATEGORY_ACCOUNT` | `AccountDashboardFragment` | 密码与账号 |
| `CATEGORY_SYSTEM` | `SystemDashboardFragment` | 系统 |
| `CATEGORY_SYSTEM_DEVELOPMENT` | `DevelopmentSettingsDashboardFragment` | 开发者选项 |
| `CATEGORY_PRIVACY` | `PrivacyDashboardFragment` | 隐私 |
| `CATEGORY_NOTIFICATIONS` | `ConfigureNotificationSettings` | 通知 |
| `CATEGORY_EMERGENCY` | `EmergencyDashboardFragment` | 紧急情况 |

反向映射（`CATEGORY_KEY_TO_PARENT_MAP`）允许搜索系统确定哪个片段宿主特定类别。

### 50.2.4 磁贴注入机制（Tile Injection Mechanism）

第三方应用和系统组件可以通过在其清单中声明带有相应 `<intent-filter>` 的 `<activity>` 来将磁贴注入到任何仪表盘中：

```xml
<activity android:name=".MySettingsActivity">
    <intent-filter>
        <action android:name="com.android.settings.action.EXTRA_SETTINGS"/>
        <category android:name="com.android.settings.category.ia.homepage"/>
    </intent-filter>
    <meta-data
        android:name="com.android.settings.title"
        android:resource="@string/my_tile_title"/>
    <meta-data
        android:name="com.android.settings.summary"
        android:resource="@string/my_tile_summary"/>
    <meta-data
        android:name="com.android.settings.icon"
        android:resource="@drawable/ic_my_tile"/>
</activity>
```

注入流程：

```mermaid
flowchart TD
    A[PackageManager scans intents] --> B[TileUtils.getCategories]
    B --> C[CategoryManager groups tiles by category key]
    C --> D[DashboardFragment.refreshDashboardTiles]
    D --> E{Tile already in screen?}
    E -- Yes --> F[Rebind preference to tile]
    E -- No --> G[Create new Preference]
    G --> H[bindPreferenceToTileAndGetObservers]
    H --> I[Set title, summary, icon, click handler]
    I --> J[Add to PreferenceScreen]
    F --> K[Register DynamicDataObservers]
    J --> K
    K --> L[Tile visible to user]
```

### 50.2.5 DashboardFeatureProviderImpl

`DashboardFeatureProviderImpl` 类（源文件：`packages/apps/Settings/src/com/android/settings/dashboard/DashboardFeatureProviderImpl.java`）提供了磁贴管理的具体实现。其关键方法是 `bindPreferenceToTileAndGetObservers()`，该方法：

1. 从磁贴设置偏好键
2. 绑定标题（静态或通过内容 URI 动态）
3. 绑定摘要（静态或通过内容 URI 动态）
4. 如果磁贴声明了开关 URI，则绑定开关状态
5. 绑定图标（静态、来自内容 URI 或原始图标提供者）
6. 设置用于导航或个人资料选择的点击处理程序

动态内容通过注册监视内容 URI 的 `DynamicDataObserver` 实例来获取。当底层数据发生变化时，观察者会触发后台获取并将结果发布到主线程：

```java
// DashboardFeatureProviderImpl.java
private void refreshSummary(Uri uri, Preference preference, DynamicDataObserver observer) {
    ThreadUtils.postOnBackgroundThread(() -> {
        final Map<String, IContentProvider> providerMap = new ArrayMap<>();
        final String summaryFromUri = TileUtils.getTextFromUri(
                mContext, uri, providerMap, META_DATA_PREFERENCE_SUMMARY);
        if (!TextUtils.equals(summaryFromUri, preference.getSummary())) {
            observer.post(() -> preference.setSummary(summaryFromUri));
        }
    });
}
```

### 50.2.6 主页面（Homepage）：TopLevelSettings

顶层设置界面由 `TopLevelSettings` 显示，它继承自 `DashboardFragment`。其 XML 布局定义在 `packages/apps/Settings/res/xml/top_level_settings.xml` 中。

主页面按 `PreferenceCategory` 分组组织：

| 类别 | 磁贴 |
|----------|-------|
| 账号（Accounts） | 注入的用户账号磁贴 |
| 连接（Connectivity） | 网络与互联网、已连接设备 |
| 个性化（Personalise） | 应用、通知、声音、显示、壁纸、优先模式、共用 |
| 系统信息（System Info） | 存储、电池、系统、关于设备 |
| 安全与隐私（Security & Privacy） | 安全中心、安全、隐私、位置、账号、紧急情况 |
| 支持（Support） | 无障碍、提示与支持 |

每个磁贴都是一个 `HomepagePreference` 控件，带有 `settings:controller` 和用于双面板高亮的 `settings:highlightableMenuKey`：

```xml
<com.android.settings.widget.HomepagePreference
    android:fragment="com.android.settings.network.NetworkDashboardFragment"
    android:icon="@drawable/ic_settings_wireless_filled"
    android:key="top_level_network"
    android:title="@string/network_dashboard_title"
    android:summary="@string/summary_placeholder"
    settings:highlightableMenuKey="@string/menu_key_network"
    settings:controller="com.android.settings.network.TopLevelNetworkEntryPreferenceController"/>
```

### 50.2.7 条件磁贴可见性（Conditional Tile Visibility）

`SettingsActivity.doUpdateTilesList()` 根据硬件能力和用户状态动态启用或禁用磁贴：

```java
// SettingsActivity.java
private void doUpdateTilesList() {
    PackageManager pm = getPackageManager();
    final boolean isAdmin = um.isAdminUser();

    somethingChanged = setTileEnabled(changedList,
            new ComponentName(packageName, WifiSettingsActivity.class.getName()),
            pm.hasSystemFeature(PackageManager.FEATURE_WIFI), isAdmin)
            || somethingChanged;

    somethingChanged = setTileEnabled(changedList,
            new ComponentName(packageName,
                Settings.BluetoothSettingsActivity.class.getName()),
            pm.hasSystemFeature(PackageManager.FEATURE_BLUETOOTH), isAdmin)
            || somethingChanged;

    somethingChanged = setTileEnabled(changedList,
            new ComponentName(packageName,
                Settings.PowerUsageSummaryActivity.class.getName()),
            mBatteryPresent, isAdmin)
            || somethingChanged;
    // ...
}
```

对于受限（非管理员）用户，只有 `SettingsGateway.SETTINGS_FOR_RESTRICTED` 中列出的片段保持可访问。

---
## 50.3 开发者选项（Developer Options）

### 50.3.1 7 次点击彩蛋（7-Tap Easter Egg）

开发者选项默认隐藏。要将其显示出来，用户需要在「关于手机」界面连续点击「版本号」选项 7 次。该功能在 `BuildNumberPreferenceController` 中实现：

**源文件**：`packages/apps/Settings/src/com/android/settings/deviceinfo/BuildNumberPreferenceController.java`

```java
// BuildNumberPreferenceController.java
static final int TAPS_TO_BE_A_DEVELOPER = 7;

@Override
public void onStart() {
    mDevHitCountdown = DevelopmentSettingsEnabler.isDevelopmentSettingsEnabled(mContext)
            ? -1 : TAPS_TO_BE_A_DEVELOPER;
}

@Override
public boolean handlePreferenceTreeClick(Preference preference) {
    if (mDevHitCountdown > 0) {
        mDevHitCountdown--;
        if (mDevHitCountdown == 0 && !mProcessingLastDevHit) {
            mDevHitCountdown++;
            // Confirm device credentials before enabling
            mProcessingLastDevHit = builder
                    .setRequestCode(REQUEST_CONFIRM_PASSWORD_FOR_DEV_PREF)
                    .setTitle(title)
                    .show();
            if (!mProcessingLastDevHit) {
                enableDevelopmentSettings();
            }
        } else if (mDevHitCountdown > 0
                && mDevHitCountdown < (TAPS_TO_BE_A_DEVELOPER - 2)) {
            mDevHitToast = Toast.makeText(mContext,
                    StringUtil.getIcuPluralsString(mContext, mDevHitCountdown,
                            R.string.show_dev_countdown),
                    Toast.LENGTH_SHORT);
            mDevHitToast.show();
        }
    }
    return true;
}
```

解锁流程包含若干安全关卡：

```mermaid
flowchart TD
    A[User taps Build Number] --> B{mDevHitCountdown > 0?}
    B -- Yes --> C[Decrement counter]
    C --> D{Counter == 0?}
    D -- Yes --> E{Password confirmation needed?}
    E -- Yes --> F[ChooseLockSettingsHelper.show]
    F --> G{Password confirmed?}
    G -- Yes --> H{Biometric identity check needed?}
    H -- Yes --> I[BiometricPrompt]
    I --> J{Biometric OK?}
    J -- Yes --> K[enableDevelopmentSettings]
    H -- No --> K
    G -- No --> L[Cancelled]
    E -- No --> K
    D -- No --> M{Counter < 5?}
    M -- Yes --> N[Show toast: N steps to developer]
    M -- No --> O[Continue silently]
    B -- No --> P[Show already a developer toast]
    K --> Q[DevelopmentSettingsEnabler.setDevelopmentSettingsEnabled true]
    Q --> R[Settings.Global.DEVELOPMENT_SETTINGS_ENABLED = 1]
    R --> S[Developer options visible in System settings]
```

启用后，该方法会写入 `Settings.Global.DEVELOPMENT_SETTINGS_ENABLED`：

```java
// BuildNumberPreferenceController.java
private void enableDevelopmentSettings() {
    mDevHitCountdown = 0;
    DevelopmentSettingsEnabler.setDevelopmentSettingsEnabled(mContext, true);
    mDevHitToast = Toast.makeText(mContext, R.string.show_dev_on, Toast.LENGTH_LONG);
    mDevHitToast.show();
    FeatureFactory.getFeatureFactory().getSearchFeatureProvider()
            .sendPreIndexIntent(mContext);
}
```

### 50.3.2 DevelopmentSettingsDashboardFragment

开发者选项的主界面位于 `packages/apps/Settings/src/com/android/settings/development/DevelopmentSettingsDashboardFragment.java`。

它继承自 `RestrictedDashboardFragment`（增加了管理员用户门控），并实现了一系列对话框宿主接口：

```java
@SearchIndexable(forTarget = SearchIndexable.ALL & ~SearchIndexable.ARC)
public class DevelopmentSettingsDashboardFragment extends RestrictedDashboardFragment
        implements OnCheckedChangeListener, OemUnlockDialogHost, AdbDialogHost,
        AdbClearKeysDialogHost, LogPersistDialogHost,
        BluetoothRebootDialog.OnRebootDialogListener,
        AbstractBluetoothPreferenceController.Callback,
        NfcRebootDialog.OnNfcRebootDialogConfirmedListener, BluetoothSnoopLogHost {
```

该界面管理屏幕顶部的一个主开关（`SettingsMainSwitchBar`）。开启开关会显示启用警告对话框；关闭开关时，如果蓝牙硬件卸载设置已被修改，则立即禁用或显示需要重启的对话框。

### 50.3.3 开发者选项分类

开发者选项页面包含超过 100 个单独的偏好设置，由位于 `packages/apps/Settings/src/com/android/settings/development/` 中的专用 `PreferenceController` 类管理。

以下是重要选项的分类概览：

#### 调试

| 控制器 | 设置项 | 效果 |
|-----------|---------|--------|
| `AdbPreferenceController` | USB 调试 | 启用 USB 开发调试的 `adbd` |
| `AdbWirelessDebuggingPreferenceController` | 无线调试 | 通过 Wi-Fi 配对的 ADB |
| `ClearAdbKeysPreferenceController` | 撤销 USB 调试授权 | 清除已授权的 RSA 密钥白名单 |
| `MockLocationAppPreferenceController` | 选择模拟位置应用 | 允许应用注入虚假 GPS 数据 |
| `WaitForDebuggerPreferenceController` | 等待调试器 | 暂停应用启动直到 JDWP 调试器连接 |
| `SelectDebugAppPreferenceController` | 选择调试应用 | 指定要调试的应用 |
| `VerifyAppsOverUsbPreferenceController` | 通过 USB 验证应用 | 扫描侧载应用的安全性 |
| `StrictModePreferenceController` | 启用严格模式 | 在主线程违规时闪烁屏幕 |
| `BugReportPreferenceController` | 生成错误报告 | 触发 `dumpstate` |

#### 绘图 / GPU

| 控制器 | 设置项 | 效果 |
|-----------|---------|--------|
| `ShowLayoutBoundsPreferenceController` | 显示布局边界 | 绘制裁剪边界、外边距、内边距 |
| `ShowKeyPressesPreferenceController` | 显示按键操作 | 高亮键盘交互 |
| `DebugGpuOverdrawPreferenceController` | 调试 GPU 过度绘制 | 用颜色编码重叠绘制 |
| `ProfileGpuRenderingPreferenceController` | 分析 GPU 渲染 | 每帧显示柱状图 |
| `ForceMSAAPreferenceController` | 强制 4x MSAA | 在 OpenGL ES 2.0 应用中启用抗锯齿 |
| `HardwareLayersUpdatesPreferenceController` | 显示硬件层更新 | 硬件层更新时闪烁绿色 |
| `HardwareOverlaysPreferenceController` | 禁用 HW 叠加层 | 强制 GPU 合成 |
| `GpuViewUpdatesPreferenceController` | 显示 GPU 视图更新 | 窗口重绘时闪烁 |
| `ShowSurfaceUpdatesPreferenceController` | 显示 Surface 更新 | SurfaceFlinger 叠加层 |

#### 动画

| 控制器 | 设置项 | 效果 |
|-----------|---------|--------|
| `WindowAnimationScalePreferenceController` | 窗口动画缩放 | 0.5倍 - 10倍或禁用 |
| `TransitionAnimationScalePreferenceController` | 过渡动画缩放 | 0.5倍 - 10倍或禁用 |
| `AnimatorDurationScalePreferenceController` | 动画时长缩放 | 0.5倍 - 10倍或禁用 |

这三个设置分别写入 `Settings.Global.WINDOW_ANIMATION_SCALE`、`Settings.Global.TRANSITION_ANIMATION_SCALE` 和 `Settings.Global.ANIMATOR_DURATION_SCALE`。

#### 网络

| 控制器 | 设置项 | 效果 |
|-----------|---------|--------|
| `MobileDataAlwaysOnPreferenceController` | 移动数据始终开启 | 当 Wi-Fi 开启时保持移动数据连接 |
| `TetheringHardwareAccelPreferenceController` | 网络共享硬件加速 | 启用或禁用硬件 NAT |
| `WifiVerboseLoggingPreferenceController` | Wi-Fi 详细日志记录 | 提高 Wi-Fi 日志级别 |
| `WifiScanThrottlingPreferenceController` | Wi-Fi 扫描节流 | 限制后台扫描 |

#### 系统

| 控制器 | 设置项 | 效果 |
|-----------|---------|--------|
| `StayAwakePreferenceController` | 保持唤醒 | 充电时屏幕从不睡眠 |
| `OemUnlockPreferenceController` | OEM 解锁 | 允许解锁引导加载程序 |
| `LocalTerminalPreferenceController` | Linux 终端 | 启用嵌入式终端 |
| `KeepActivitiesPreferenceController` | 不保留活动 | 离开时销毁每个活动 |
| `BackgroundProcessLimitPreferenceController` | 后台进程限制 | 0-4或标准限制 |
| `LogdSizePreferenceController` | 日志记录器缓冲区大小 | 64K - 16M |

#### 蓝牙

| 控制器 | 设置项 | 效果 |
|-----------|---------|--------|
| `BluetoothCodecListPreferenceController` | 蓝牙音频编解码器 | SBC、AAC、aptX、LDAC |
| `BluetoothSampleRateDialogPreferenceController` | 采样率 | 45.1 / 48 / 88.2 / 96 kHz |
| `BluetoothBitPerSampleDialogPreferenceController` | 每样本位数 | 16 / 24 / 32 |
| `BluetoothA2dpHwOffloadPreferenceController` | 禁用 BT A2DP 硬件卸载 | 强制软件编码 |
| `BluetoothLeAudioHwOffloadPreferenceController` | 禁用 BT LE 音频硬件卸载 | 强制软件处理 LE 音频 |
| `BluetoothSnoopLogPreferenceController` | 启用蓝牙 HCI 监听日志 | 完整 / 过滤 / 禁用 |

### 50.3.4 开发者选项的门控机制

开发者选项通过 `Settings.Global.DEVELOPMENT_SETTINGS_ENABLED` 进行全局门控。界面在启动时检查该值：

```java
// DevelopmentSettingsDashboardFragment.java
@Override
public void onCreate(Bundle icicle) {
    super.onCreate(icicle);
    if (!um.isAdminUser()) {
        Toast.makeText(context, R.string.dev_settings_available_to_admin_only_warning,
                Toast.LENGTH_SHORT).show();
        finish();
    } else if (!DevelopmentSettingsEnabler.isDevelopmentSettingsEnabled(context)) {
        Toast.makeText(context, R.string.dev_settings_disabled_warning,
                Toast.LENGTH_SHORT).show();
        finish();
    }
}
```

此外，界面在该设置 URI 上注册一个 `ContentObserver`，以检测外部更改（例如 `adb shell settings put global development_settings_enabled 0`），并在需要时自动禁用：

```java
// DevelopmentSettingsDashboardFragment.java
private final ContentObserver mDeveloperSettingsObserver = new ContentObserver(...) {
    @Override
    public void onChange(boolean selfChange, Uri uri) {
        final boolean developmentEnabledState =
                DevelopmentSettingsEnabler.isDevelopmentSettingsEnabled(activity);
        final boolean switchState = mSwitchBar.isChecked();
        if (developmentEnabledState != switchState) {
            if (!developmentEnabledState) {
                disableDeveloperOptions();
                activity.runOnUiThread(() -> finishFragment());
            }
        }
    }
};
```

### 50.3.5 SystemProperties 集成

许多开发者选项同时写入 `Settings.Global` / `Settings.Secure` 和 `SystemProperties`。界面注册了一个系统属性更改回调：

```java
SystemProperties.addChangeCallback(mSystemPropertiesChanged);
```

当系统属性更改时，回调会在主线程触发 `updatePreferenceStates()`，以刷新所有偏好设置的摘要和状态。

在切换开发者选项开启或关闭后，界面会调用 `SystemPropPoker.getInstance().poke()` 来通知所有系统服务属性已更改。

### 50.3.6 桌面体验开发者开关

Android 17 将原先仅作为标志实验的连接显示 / 桌面窗口工作提升为一等开发者开关。这些控制器位于自己的子包中：`packages/apps/Settings/src/com/android/settings/development/desktopexperience/`，并在 `DevelopmentSettingsDashboardFragment.buildPreferenceControllers()` 中与其他窗口管理控制器一起注册：

```java
// DevelopmentSettingsDashboardFragment.java
controllers.add(new FreeformWindowsPreferenceController(context, fragment));
controllers.add(new DesktopModePreferenceController(context, fragment));
controllers.add(new DesktopModeSecondaryDisplayPreferenceController(context, fragment));
controllers.add(new DesktopExperiencePreferenceController(context, fragment));
```

每个控制器写入一个 `Settings.Global` 开发键：

| 控制器 | 写入的全局键 | 效果 |
|-----------|--------------------|--------|
| `FreeformWindowsPreferenceController` | `DEVELOPMENT_ENABLE_FREEFORM_WINDOWS_SUPPORT` | 旧式自由窗口覆盖 |
| `DesktopModePreferenceController` | `DEVELOPMENT_OVERRIDE_DESKTOP_MODE_FEATURES` | 在内置显示屏上强制桌面窗口 |
| `DesktopModeSecondaryDisplayPreferenceController` | `DEVELOPMENT_FORCE_DESKTOP_MODE_ON_EXTERNAL_DISPLAYS` | 在连接的外置显示屏上强制桌面模式 |
| `DesktopExperiencePreferenceController` | `DEVELOPMENT_OVERRIDE_DESKTOP_EXPERIENCE_FEATURES` | 捆绑桌面体验功能集的主覆盖 |

两个较新的覆盖不使用简单的开/关整数。它们存储一个 `android.window.DesktopModeFlags.ToggleOverride` 值——`OVERRIDE_UNSET`、`OVERRIDE_OFF` 或 `OVERRIDE_ON`——这样开关可以将“保持构建默认值”表示为与显式强制开启或关闭不同的状态。`DesktopExperiencePreferenceController` 读取 `DesktopState`（来自 `com.android.wm.shell.shared.desktopmode`）来决定该开关是否适用，并且由于更改桌面功能集需要重新初始化窗口管理状态，它实现了 `RebootConfirmationDialogHost`，并在值更改后提示重启。

---
## 50.4 设置提供程序（Settings Provider）

### 50.4.1 概述

「SettingsProvider」是一个「ContentProvider」，作为所有系统设置的持久化存储后端。它是启动期间最早初始化的提供程序之一，运行在「system_server」进程中。

**源文件**：`frameworks/base/packages/SettingsProvider/src/com/android/providers/settings/SettingsProvider.java`

正如源文档所述：

> 这个类是一个发布系统设置的内容提供程序。它可以通过内容提供程序 API 或自定义调用命令进行访问。后者速度更快，是访问平台设置的首选方式。

### 50.4.2 三个命名空间

设置分为三个命名空间，每个具有不同的访问控制和作用域：

| 命名空间 | 类 | 作用域 | 权限 | 示例 |
|-----------|-------|-------|------------|----------|
| **系统（System）** | `Settings.System` | 每用户、每设备 | `WRITE_SETTINGS`（危险级） | 铃声音量、屏幕亮度、字体大小 |
| **安全（Secure）** | `Settings.Secure` | 每用户、每设备 | 签名级别 | 位置模式、无障碍服务、默认输入法 |
| **全局（Global）** | `Settings.Global` | 所有用户、设备范围 | 签名级别 | 飞行模式、开发者设置开关、ADB 开关 |

另外还有两个内部命名空间：

| 命名空间 | 用途 |
|-----------|---------|
| `SSAID` | 每应用唯一 ID（`Settings.Secure.ANDROID_ID`） |
| `Config` | 「DeviceConfig」标志（功能标志、服务端推送的实验） |

提供程序为每个命名空间定义了表常量：

```java
// SettingsProvider.java
public static final String TABLE_SYSTEM = "system";
public static final String TABLE_SECURE = "secure";
public static final String TABLE_GLOBAL = "global";
public static final String TABLE_SSAID = "ssaid";
public static final String TABLE_CONFIG = "config";
```

### 50.4.3 存储机制

尽管有遗留的表名，设置并**不**存储在 SQLite 中。现代 Android 使用「SettingsState」，将每个命名空间存储为一个 XML 文件：

```
/data/system/users/<userId>/settings_system.xml
/data/system/users/<userId>/settings_secure.xml
/data/system/users/0/settings_global.xml
```

每个设置是一个键值对，存储为：

```xml
<setting id="42" name="screen_brightness" value="128"
    package="com.android.settings" defaultValue="128"
    defaultSysSet="true" tag="" />
```

设置在创建提供程序时同步加载，在变更时异步持久化。关键设置（例如 `DEVICE_PROVISIONED`）会同步持久化：

```java
// SettingsProvider.java
private static final Set<String> CRITICAL_GLOBAL_SETTINGS = new ArraySet<>();
static {
    CRITICAL_GLOBAL_SETTINGS.add(Settings.Global.DEVICE_PROVISIONED);
}

private static final Set<String> CRITICAL_SECURE_SETTINGS = new ArraySet<>();
static {
    CRITICAL_SECURE_SETTINGS.add(Settings.Secure.USER_SETUP_COMPLETE);
}
```

### 50.4.4 调用方法 API

虽然「SettingsProvider」实现了标准的 ContentProvider 查询/插入接口，但更推荐的访问路径是 `call()` 方法，它避免了游标开销。`call()` 方法根据方法字符串进行分发：

```java
// SettingsProvider.java
@Override
public Bundle call(String method, String name, Bundle args) {
    switch (method) {
        case Settings.CALL_METHOD_GET_GLOBAL -> {
            Setting setting = getGlobalSetting(name);
            return packageValueForCallResult(...);
        }
        case Settings.CALL_METHOD_GET_SECURE -> {
            Setting setting = getSecureSetting(name, requestingUserId, callingDeviceId);
            return packageValueForCallResult(...);
        }
        case Settings.CALL_METHOD_GET_SYSTEM -> {
            Setting setting = getSystemSetting(name, requestingUserId, callingDeviceId);
            return packageValueForCallResult(...);
        }
        case Settings.CALL_METHOD_PUT_GLOBAL -> {
            insertGlobalSetting(name, value, tag, makeDefault, requestingUserId, ...);
        }
        case Settings.CALL_METHOD_PUT_SECURE -> {
            insertSecureSetting(name, value, tag, makeDefault, requestingUserId, ...);
        }
        case Settings.CALL_METHOD_PUT_SYSTEM -> {
            insertSystemSetting(name, value, requestingUserId, overrideableByRestore);
        }
        // DELETE, RESET, LIST methods...
    }
}
```

### 50.4.5 设置迁移

在不同的 Android 版本之间，设置会在命名空间之间迁移。提供程序维护了跟踪这些迁移的静态集合：

```java
// SettingsProvider.java
static final Set<String> sSecureMovedToGlobalSettings = new ArraySet<>();
static {
    Settings.Secure.getMovedToGlobalSettings(sSecureMovedToGlobalSettings);
}

static final Set<String> sSystemMovedToGlobalSettings = new ArraySet<>();
static {
    Settings.System.getMovedToGlobalSettings(sSystemMovedToGlobalSettings);
}

static final Set<String> sSystemMovedToSecureSettings = new ArraySet<>();
static {
    Settings.System.getMovedToSecureSettings(sSystemMovedToSecureSettings);
}
```

当客户端查询 `Settings.System` 中一个已迁移到 `Settings.Global` 的键时，提供程序会透明地重定向查询。

### 50.4.6 内容观察者模式（Content Observer Pattern）

「Settings」API 通过「ContentObserver」提供变更通知机制。任何组件都可以注册以监视特定的设置：

```java
// Registering a content observer
ContentResolver cr = context.getContentResolver();
Uri uri = Settings.System.getUriFor(Settings.System.SCREEN_BRIGHTNESS);
cr.registerContentObserver(uri, false, new ContentObserver(handler) {
    @Override
    public void onChange(boolean selfChange) {
        int brightness = Settings.System.getInt(cr,
            Settings.System.SCREEN_BRIGHTNESS, 128);
        // React to brightness change
    }
});
```

通知流程：

```mermaid
sequenceDiagram
    participant App as Settings App
    participant SP as SettingsProvider
    participant SS as SettingsState
    participant CR as ContentResolver
    participant Obs as ContentObserver

    App->>SP: call("PUT_SYSTEM", "screen_brightness", 200)
    SP->>SS: insertSettingLocked("screen_brightness", "200")
    SS->>SS: persistToXml (async)
    SP->>CR: notifyChange(uri)
    CR->>Obs: onChange(selfChange=false)
    Obs->>SP: call("GET_SYSTEM", "screen_brightness")
    SP-->>Obs: Bundle("value" = "200")
```

### 50.4.7 验证

`Settings.System` 的值使用一组「Validator」类进行验证，以防止应用写入无效数据：

```java
// SettingsProvider uses SystemSettingsValidators
import android.provider.settings.validators.SystemSettingsValidators;
import android.provider.settings.validators.Validator;
```

例如，`SCREEN_BRIGHTNESS` 经过验证以确保其在硬件支持范围内。`Settings.Global` 和 `Settings.Secure` 不进行验证，因为它们只能由特权调用者写入。

### 50.4.8 每用户和每设备设置

`Settings.System` 和 `Settings.Secure` 是每用户的：每个 Android 用户配置文件都有自己的一组值。`Settings.Global` 是设备范围的，存储在用户 0 下。

从 Android 14 开始，设置还支持每虚拟设备作用域。当从虚拟设备上下文查询设置时，提供程序首先检查设备特定的覆盖值，然后回退到默认设备：

```java
// SettingsProvider.java, call() method
case Settings.CALL_METHOD_GET_SECURE -> {
    Setting setting = getSecureSetting(name, requestingUserId, callingDeviceId);
    if (callingDeviceId != Context.DEVICE_ID_DEFAULT
            && (setting == null || setting.isNull())) {
        setting = getSecureSetting(name, requestingUserId, Context.DEVICE_ID_DEFAULT);
    }
    return packageValueForCallResult(...);
}
```

### 50.4.9 常用设置参考

最常用设置的快速参考：

| 命名空间 | 键 | 类型 | 描述 |
|-----------|-----|------|-------------|
| 系统 | `screen_brightness` | int | 手动亮度（0-255） |
| 系统 | `screen_brightness_mode` | int | 0=手动，1=自动 |
| 系统 | `font_scale` | float | 显示字体缩放因子 |
| 系统 | `ringtone` | string | 默认铃声 URI |
| 安全 | `android_id` | string | 每应用唯一设备 ID |
| 安全 | `enabled_accessibility_services` | string | 以冒号分隔的无障碍服务列表 |
| 安全 | `location_mode` | int | 位置访问模式 |
| 安全 | `default_input_method` | string | 当前输入法的组件名称 |
| 全局 | `airplane_mode_on` | int | 0=关闭，1=开启 |
| 全局 | `development_settings_enabled` | int | 0=隐藏，1=显示 |
| 全局 | `adb_enabled` | int | 0=禁用，1=启用 |
| 全局 | `window_animation_scale` | float | 窗口动画速度倍数 |
| 全局 | `transition_animation_scale` | float | Activity 过渡速度倍数 |
| 全局 | `animator_duration_scale` | float | ValueAnimator 速度倍数 |
| 全局 | `device_provisioned` | int | 0=设置向导待完成，1=已配置 |
## 50.5 搜索与索引（Search and Indexing）

### 50.5.1 为什么设置搜索如此复杂

设置应用包含数百个分散在数十个片段（fragments）中的独立偏好设置项。要使所有这些项都可搜索，需要一个索引系统，该系统能够：

1. 解析每个 XML 偏好设置界面，提取标题、摘要和键值
2. 收集通过代码创建的偏好设置的原始数据
3. 索引第三方应用注入的磁贴（tiles）
4. 追踪当前不可用的偏好设置（非可索引键）
5. 将这些数据提供给设置智能（Settings Intelligence）应用进行排序和展示

### 50.5.2 @SearchIndexable 注解

每个参与搜索的片段都使用 `@SearchIndexable` 进行注解：

```java
@SearchIndexable
public class MyDeviceInfoFragment extends DashboardFragment { ... }

@SearchIndexable(forTarget = SearchIndexable.ALL & ~SearchIndexable.ARC)
public class DevelopmentSettingsDashboardFragment extends RestrictedDashboardFragment { ... }
```

该注解在编译时由设置搜索注解处理器（annotation processor）处理，生成所有可索引类的注册表。

### 50.5.3 BaseSearchIndexProvider

每个可索引片段都声明一个 `public static final BaseSearchIndexProvider SEARCH_INDEX_DATA_PROVIDER` 字段。该提供者实现了 `Indexable.SearchIndexProvider` 接口：

**源文件**：`packages/apps/Settings/src/com/android/settings/search/BaseSearchIndexProvider.java`

该提供者提供三种类型的数据：

**XML 资源**——要解析的偏好设置界面 XML 文件：

```java
@Override
public List<SearchIndexableResource> getXmlResourcesToIndex(Context context, boolean enabled) {
    if (mXmlRes != 0) {
        final SearchIndexableResource sir = new SearchIndexableResource(context);
        sir.xmlResId = mXmlRes;
        return Arrays.asList(sir);
    }
    return null;
}
```

**原始数据**——通过代码生成的搜索条目：

```java
@Override
public List<SearchIndexableRaw> getRawDataToIndex(Context context, boolean enabled) {
    final List<SearchIndexableRaw> raws = new ArrayList<>();
    final List<AbstractPreferenceController> controllers = getPreferenceControllers(context);
    for (AbstractPreferenceController controller : controllers) {
        if (controller instanceof BasePreferenceController) {
            ((BasePreferenceController) controller).updateRawDataToIndex(raws);
        }
    }
    return raws;
}
```

**非可索引键**——要从搜索结果中排除的键：

```java
@Override
@CallSuper
public List<String> getNonIndexableKeys(Context context) {
    final List<String> nonIndexableKeys = new ArrayList<>();
    if (!isPageSearchEnabled(context)) {
        nonIndexableKeys.addAll(getNonIndexableKeysFromXml(context, true));
        return nonIndexableKeys;
    }
    nonIndexableKeys.addAll(getNonIndexableKeysFromXml(context, false));
    updateNonIndexableKeysFromControllers(context, nonIndexableKeys);
    return nonIndexableKeys;
}
```

非可索引键机制确保当前不可用的偏好设置（例如，开发者模式关闭时的 USB 调试选项）不会出现在搜索结果中。这由每个控制器的 `getAvailabilityStatus()` 驱动：

```java
// BasePreferenceController.java
public void updateNonIndexableKeys(List<String> keys) {
    final String key = getPreferenceKey();
    if (!keys.contains(key) && !isAvailableForSearch()) {
        keys.add(key);
    }
}
```

### 50.5.4 SettingsSearchIndexablesProvider

`SettingsSearchIndexablesProvider` 是一个内容提供者（ContentProvider），供设置智能应用查询以构建其搜索索引。

**源文件**：`packages/apps/Settings/src/com/android/settings/search/SettingsSearchIndexablesProvider.java`

它实现了 `SearchIndexablesContract` 协议，通过基于游标（cursor）的查询提供四种类型的数据：

```mermaid
flowchart LR
    SI[Settings Intelligence] -->|queryXmlResources| SSIP[SettingsSearchIndexablesProvider]
    SI -->|queryRawData| SSIP
    SI -->|queryNonIndexableKeys| SSIP
    SI -->|queryDynamicRawData| SSIP
    SI -->|querySiteMapPairs| SSIP
    SI -->|querySliceUriPairs| SSIP
    SSIP -->|iterates| SIR[SearchIndexableResources]
    SIR -->|getSearchIndexProvider| BSP[BaseSearchIndexProvider instances]
    BSP -->|getXmlResourcesToIndex| XML[XML Preference files]
    BSP -->|getRawDataToIndex| RAW[Raw search data]
    BSP -->|getNonIndexableKeys| NIK[Non-indexable keys]
```

该提供者还构建了一个**站点地图**（site map）——片段之间的父子关系——以便设置智能应用在搜索结果中显示面包屑路径：

```java
// SettingsSearchIndexablesProvider.java
@Override
public Cursor querySiteMapPairs() {
    final MatrixCursor cursor = new MatrixCursor(SITE_MAP_COLUMNS);
    final List<DashboardCategory> categories =
            FeatureFactory.getFeatureFactory()
                .getDashboardFeatureProvider().getAllCategories();
    for (DashboardCategory category : categories) {
        final String parentClass = CATEGORY_KEY_TO_PARENT_MAP.get(category.key);
        for (Tile tile : category.getTiles()) {
            String childClass = tile.getMetaData().getString(
                    SettingsActivity.META_DATA_KEY_FRAGMENT_CLASS);
            cursor.newRow()
                    .add(SiteMapColumns.PARENT_CLASS, parentClass)
                    .add(SiteMapColumns.CHILD_CLASS, childClass);
        }
    }
    return cursor;
}
```

### 50.5.5 注入索引（Injection Indexing）

通过仪表盘系统注入的第三方磁贴也是可搜索的。`getInjectionIndexableRawData()` 方法遍历所有分类，并为每个符合条件的磁贴创建 `SearchIndexableRaw` 条目：

```java
// SettingsSearchIndexablesProvider.java
List<SearchIndexableRaw> getInjectionIndexableRawData(Context context) {
    for (DashboardCategory category : dashboardFeatureProvider.getAllCategories()) {
        for (Tile tile : category.getTiles()) {
            if (!isEligibleForIndexing(currentPackageName, tile)) {
                continue;
            }
            final SearchIndexableRaw raw = new SearchIndexableRaw(context);
            raw.title = tile.getTitle(context).toString();
            raw.key = dashboardFeatureProvider.getDashboardKeyForTile(tile);
            raw.summaryOn = tile.getSummary(context).toString();
            raw.className = CATEGORY_KEY_TO_PARENT_MAP.get(tile.getCategory());
            rawList.add(raw);
        }
    }
    return rawList;
}
```

`isEligibleForIndexing()` 方法跳过设置应用自身的 Activity 磁贴（这些磁贴通过自己的片段进行索引），并尊重 `isSearchable()` 标志。

### 50.5.6 动态原始数据（Dynamic Raw Data）

有些搜索结果需要在查询时生成，而非索引时。`queryDynamicRawData()` 方法调用每个提供者的 `getDynamicRawDataToIndex()`：

```java
// BaseSearchIndexProvider.java
@Override
@CallSuper
public List<SearchIndexableRaw> getDynamicRawDataToIndex(Context context, boolean enabled) {
    final List<SearchIndexableRaw> dynamicRaws = new ArrayList<>();
    if (!isPageSearchEnabled(context)) {
        return dynamicRaws;
    }
    final List<AbstractPreferenceController> controllers = getPreferenceControllers(context);
    for (AbstractPreferenceController controller : controllers) {
        if (controller instanceof BasePreferenceController) {
            ((BasePreferenceController) controller).updateDynamicRawDataToIndex(dynamicRaws);
        }
    }
    return dynamicRaws;
}
```

这用于标题或摘要会动态变化的偏好设置（例如，当前的 Wi-Fi 网络名称）。

### 50.5.7 SearchFeatureProvider

`SearchFeatureProvider` 接口将设置应用连接到设置智能应用：

**源文件**：`packages/apps/Settings/src/com/android/settings/search/SearchFeatureProvider.java`

它提供：

- `getSearchIndexableResources()`——返回编译时生成的注册表
- `getSettingsIntelligencePkgName()`——返回搜索应用的包名
- `initSearchToolbar()`——初始化主页上的搜索栏
- `buildSearchIntent()`——创建启动搜索界面的意图（Intent）
- `sendPreIndexIntent()`——设置应用调用的钩子（hook）（例如在启用开发者选项后），让 OEM 构建触发预索引；AOSP 默认实现为空操作（no-op）

搜索工具栏在主页上初始化，并触发到设置智能搜索 Activity 的转换：

```java
// SearchFeatureProvider.java
default void initSearchToolbar(@NonNull FragmentActivity activity, @Nullable View toolbar,
        int pageId) {
    // ...
    final Intent intent = buildSearchIntent(context, pageId)
            .addFlags(Intent.FLAG_ACTIVITY_CLEAR_TOP);
    toolbar.setOnClickListener(tb -> startSearchActivity(context, activity, pageId, intent));
    toolbar.setHandwritingDelegatorCallback(
            () -> startSearchActivity(context, activity, pageId, intent));
}
```

### 50.5.8 端到端搜索流程

```mermaid
sequenceDiagram
    participant User
    participant Homepage as Settings Homepage
    participant SI as Settings Intelligence
    participant SSIP as SettingsSearchIndexablesProvider
    participant BSP as BaseSearchIndexProvider

    User->>Homepage: Tap search bar
    Homepage->>SI: startActivity(searchIntent)
    SI->>SSIP: queryXmlResources()
    SSIP->>BSP: getXmlResourcesToIndex()
    BSP-->>SSIP: List of XML resource IDs
    SI->>SSIP: queryRawData()
    SSIP->>BSP: getRawDataToIndex()
    BSP-->>SSIP: List of SearchIndexableRaw
    SI->>SSIP: queryNonIndexableKeys()
    SSIP->>BSP: getNonIndexableKeys()
    BSP-->>SSIP: List of excluded keys
    SI->>SSIP: querySiteMapPairs()
    SSIP-->>SI: Parent-child fragment map
    SI->>SI: Build search index
    User->>SI: Type query "bluetooth"
    SI->>SI: Search index for matches
    SI-->>User: Display results with breadcrumbs
    User->>SI: Tap result
    SI->>Homepage: Deep-link intent to fragment
```

### 50.5.9 SettingsIntelligence 应用

以上所有内容描述了设置端的约定：注解、提供者以及设置导出的键。*消费者* 是一个单独的 APK，`packages/apps/SettingsIntelligence`，包名 `com.android.settings.intelligence`。它拥有搜索界面、搜索索引数据库和推荐后端，因此设置应用本身不附带搜索索引或推荐排序逻辑。

该应用持有 `READ_SEARCH_INDEXABLES` 权限，并查询所有响应 `android.content.action.SEARCH_INDEXABLES_PROVIDER` 意图的提供者，而不仅仅是设置提供者。任何系统应用都可以发布一个 `SearchIndexablesProvider`，其偏好设置即可从设置搜索栏中搜索到。

**搜索索引**。`IndexDatabaseHelper`（位于 `search/indexing/` 中）打开一个名为 `search_index.db` 的 SQLite 数据库，其主表 `prefs_index` 是一个用于全文匹配的 FTS4 虚拟表。`site_map` 表也是 FTS4；`meta_index`（索引元数据行）和 `saved_queries` 是普通表：

**源文件**：`packages/apps/SettingsIntelligence/src/com/android/settings/intelligence/search/indexing/IndexDatabaseHelper.java`

```java
// IndexDatabaseHelper.java
private static final String DATABASE_NAME = "search_index.db";
private static final int DATABASE_VERSION = 121;

interface Tables {
    String TABLE_PREFS_INDEX = "prefs_index";    // FTS4 virtual table
    String TABLE_SITE_MAP = "site_map";          // FTS4: parent/child breadcrumbs
    String TABLE_META_INDEX = "meta_index";      // build fingerprint, locale
    String TABLE_SAVED_QUERIES = "saved_queries";
}
```

当元数据行显示构建指纹或语言设置已过期时，`DatabaseIndexingManager` 会重建索引。它调用 `PreIndexDataCollector` 来遍历注册的提供者，通过 `IndexDataConverter` 转换每一行，并将结果写入 `prefs_index`。重建由搜索界面触发，而非通过广播：打开搜索时会调用 `SearchFeatureProviderImpl.updateIndexAsync()`（来自 `SearchFragment`），该方法委托给 `DatabaseIndexingManager.indexDatabase()`。仅当 `IndexDatabaseHelper.isFullIndex()` 报告存储的构建指纹或语言设置不再匹配时，才执行完整重新索引；否则执行增量更新。

**查询路径**。`SearchActivity` 托管 `SearchFragment`，后者将每次按键分发给 `SearchResultAggregator`。聚合器将查询并行分发到多个 `SearchQueryTask` 实现：`DatabaseResultTask` 对 `prefs_index` 执行 FTS4 匹配，而 `InstalledAppResultTask`、`InputDeviceResultTask` 和 `AccessibilityServiceResultTask` 添加不在静态索引中的结果。结果合并、去重并排序后显示。`SavedQueryController` 将最近的查询记录到 `saved_queries` 表中，以便空白搜索界面可以显示最近的搜索。

**推荐后端**。同一个 APK 导出一个 `SuggestionService`，绑定在 `BIND_SETTINGS_SUGGESTIONS_SERVICE` 权限下。它扩展了框架类 `android.service.settings.suggestions.SuggestionService`，因此系统界面（SystemUI）和设置主页的推荐芯片可以调用它：

**源文件**：`packages/apps/SettingsIntelligence/src/com/android/settings/intelligence/suggestions/SuggestionService.java`

```java
public class SuggestionService extends
        android.service.settings.suggestions.SuggestionService {
    @Override
    public List<Suggestion> onGetSuggestions() { /* ... */ }
    @Override
    public void onSuggestionDismissed(Suggestion suggestion) { /* ... */ }
    @Override
    public void onSuggestionLaunched(Suggestion suggestion) { /* ... */ }
}
```

候选推荐来自 `SuggestionParser`，并通过 `suggestions/eligibility/` 中的 `*EligibilityChecker` 类进行过滤。`CandidateSuggestion` 在 `initIsEligible()` 中按顺序运行这些检查（提供者、连接、功能、账户、已忽略、车载），并缓存结果；`isEligible()` 直接返回缓存的标志。符合条件的候选推荐再通过 `SuggestionRanker` 排序。排序器通过 `SuggestionFeaturizer` 将每个候选推荐转换为特征向量，并使用固定权重的线性函数进行评分：特征（例如推荐是否显示过、被忽略过、被点击过以及距离现在的时间）的加权和（点积）。权重保存在 `WEIGHTS` 映射中的常量，得分直接用作排序键，运行时没有应用 sigmoid 函数（源代码注释指出权重是通过训练二分类器离线拟合的）。每个推荐的特征持久化在 `SuggestionEventStore` 中，忽略和启动操作通过 `onSuggestionDismissed` 和 `onSuggestionLaunched` 反馈，以便被忽略的推荐不再出现。

---
## 50.6 主题与用户界面（UI）

### 50.6.1 设置中的 Material Design

设置应用历经多种设计语言演变：

- **Holo**（Android 4.x）：深色 ActionBar 搭配偏好列表
- **Material Design 1**（Android 5.x-8.x）：白色卡片、可折叠工具栏（CollapsingToolbar）
- **Material Design 2**（Android 9-11）：圆角、强调色
- **Material Design 3 / Material You**（Android 12+）：动态色彩、大标题
- **表现性设计（Expressive Design）**（Android 16+）：新图标样式、增强的排版

当前主题在运行时选定：

```java
// SettingsBaseActivity.java
if (isToolbarEnabled() && !isAnySetupWizard) {
    int resId = SettingsThemeHelper.isExpressiveTheme(getApplicationContext())
            ? EXPRESSIVE_LAYOUT_ID : COLLAPSING_LAYOUT_ID;
    super.setContentView(resId);
}
```

子设置页面根据上下文应用主题：

```java
// SettingsActivity.java
if (isSubSettings(intent) && !WizardManagerHelper.isAnySetupWizard(getIntent())) {
    int themeId = SettingsThemeHelper.isExpressiveTheme(this)
            ? R.style.Theme_SubSettings_Expressive : R.style.Theme_SubSettings;
    setTheme(themeId);
}
```

### 50.6.2 偏好控件

设置应用使用了除标准 AndroidX `Preference` 库之外的多个自定义偏好控件：

| 控件 | 来源 | 用途 |
|--------|--------|---------|
| `HomepagePreference` | `widget/HomepagePreference.java` | 首页磁贴，包含图标、标题、摘要 |
| `SettingsMainSwitchBar` | `widget/SettingsMainSwitchBar.java` | 页面级主开关（例如 Wi-Fi、开发者选项） |
| `PrimarySwitchPreference` | `settingslib/` | 右侧带独立开关的偏好项 |
| `SummaryPreference` | `SummaryPreference.java` | 包含主/副文本和图表的偏好项 |
| `RestrictedSwitchPreference` | `RestrictedSwitchPreference` | 显示管理员限制信息的开关 |
| `LayoutPreference` | `settingslib/` | 在偏好行内包裹自定义布局 |
| `SelectorWithWidgetPreference` | `settingslib/` | 单选按钮偏好项 |
| `CustomListPreference` | `CustomListPreference.java` | 带自定义对话框的列表偏好项 |

### 50.6.3 可折叠工具栏（Collapsing Toolbar）

首页和子页面均使用可折叠工具栏，滚动到顶部时显示大标题，滚动时折叠为操作栏（ActionBar）。

工具栏实现位于 `settingslib`：

```
frameworks/libs/settingslib/CollapsingToolbarBaseActivity/
    src/com/android/settingslib/collapsingtoolbar/
        CollapsingToolbarDelegate.java
        FloatingToolbarHandler.java
```

`SettingsBaseActivity` 在 `onCreate()` 中初始化工具栏委托：

```java
// SettingsBaseActivity.java
mCollapsingToolbarLayout = findViewById(
    com.android.settingslib.collapsingtoolbar.R.id.collapsing_toolbar);
mAppBarLayout = findViewById(R.id.app_bar);
getToolbarDelegate().initCollapsingToolbar(mCollapsingToolbarLayout, mAppBarLayout);
```

### 50.6.4 大屏幕双窗格布局

在平板电脑和折叠屏设备上，设置应用使用**活动嵌入（Activity Embedding）**来显示双窗格布局：左侧为首页列表，右侧为选中的设置页面。

关键类位于 `packages/apps/Settings/src/com/android/settings/activityembedding/`：

| 文件 | 用途 |
|------|---------|
| `ActivityEmbeddingUtils.java` | 检查是否启用嵌入且屏幕足够大 |
| `ActivityEmbeddingRulesController.java` | 为设置活动注册 `SplitPairRule` |
| `EmbeddedDeepLinkUtils.kt` | 处理双窗格模式下的深层链接 |

`SettingsHomepageActivity` 检测双窗格状态：

```java
// SettingsHomepageActivity.java
mIsEmbeddingActivityEnabled = ActivityEmbeddingUtils.isEmbeddingActivityEnabled(this);
```

嵌入激活时，点击首页磁贴会在右侧窗格显示子设置页面，同时保持首页在左侧可见。`TopLevelHighlightMixin` 会高亮左侧窗格中选中的磁贴。

嵌入规则使用 Jetpack WindowManager 库注册为 `SplitPairRule` 对象：

```mermaid
flowchart TD
    A[SettingsHomepageActivity.onCreate] --> B{Is Embedding Enabled?}
    B -- Yes --> C[Register SplitPairRules]
    C --> D[SplitController manages layout]
    D --> E{Screen wide enough?}
    E -- Yes --> F["Two-pane: Homepage + SubSettings"]
    E -- No --> G[Single-pane: full-screen navigation]
    B -- No --> G
    F --> H[TopLevelHighlightMixin highlights selected tile]
    H --> I[User sees selected tile highlighted on left]
```

活动处于双窗格模式时，`SettingsActivity.shouldShowMultiPaneDeepLink()` 会检测深层链接意图，并通过首页跳板重定向它们，以确保两个窗格都可见。

### 50.6.5 首页图标配色方案

在表现性主题中，首页图标使用配色方案系统。每个磁贴可以在其元数据中声明图标配色方案：

```java
// DashboardFeatureProviderImpl.java
@VisibleForTesting
enum ColorScheme {
    blue_variant(R.color.homepage_blue_variant_fg, R.color.homepage_blue_variant_bg),
    blue(R.color.homepage_blue_fg, R.color.homepage_blue_bg),
    pink(R.color.homepage_pink_fg, R.color.homepage_pink_bg),
    orange(R.color.homepage_orange_fg, R.color.homepage_orange_bg),
    yellow(R.color.homepage_yellow_fg, R.color.homepage_yellow_bg),
    green(R.color.homepage_green_fg, R.color.homepage_green_bg),
    grey(R.color.homepage_grey_fg, R.color.homepage_grey_bg),
    cyan(R.color.homepage_cyan_fg, R.color.homepage_cyan_bg),
    red(R.color.homepage_red_fg, R.color.homepage_red_bg),
    purple(R.color.homepage_purple_fg, R.color.homepage_purple_bg);
}
```

图标渲染为 `AdaptiveIcon`，前景着色，背景填充方案中的背景色。

### 50.6.6 设置向导集成

当设置应用在设置向导期间启动时，会应用特殊主题和过渡效果：

```java
// SettingsBaseActivity.java
final boolean isAnySetupWizard = WizardManagerHelper.isAnySetupWizard(getIntent());
if (isAnySetupWizard) {
    TransitionHelper.applyForwardTransition(this);
    TransitionHelper.applyBackwardTransition(this);
    if (this instanceof SubSettings) {
        if (SettingsThemeHelper.isExpressiveTheme(this)) {
            setTheme(R.style.SettingsPreferenceTheme_SetupWizard_Expressive);
        } else {
            setTheme(R.style.SettingsPreferenceTheme_SetupWizard);
        }
        ThemeHelper.trySetSuwTheme(this);
    }
}
```

设置向导主题会移除工具栏、添加滑动过渡效果，并使用 Google 的 SetupDesign 库实现一致的外观和感受。

### 50.6.7 全屏显示

现代 Android 设置应用使用全屏显示，内容延伸到系统栏后方。`SettingsBaseActivity` 中的 `Utils.setupEdgeToEdge()` 调用启用了此功能：

- 状态栏透明
- 导航栏透明
- 内容使用 `WindowInsetsCompat` 处理内边距

### 50.6.8 圆角偏好适配器

在首页上，偏好项使用 `RoundCornerPreferenceAdapter` 渲染为圆角：

```java
// TopLevelSettings.java
@Override
protected RecyclerView.Adapter onCreateAdapter(PreferenceScreen preferenceScreen) {
    if (mIsEmbeddingActivityEnabled && (getActivity() instanceof SettingsHomepageActivity)) {
        return mHighlightMixin.onCreateAdapter(this, preferenceScreen, mScrollNeeded);
    }
    return new RoundCornerPreferenceAdapter(preferenceScreen);
}
```

---
## 50.7 深入探讨：CategoryManager 与磁贴加载

### 50.7.1 CategoryManager 作为单例

`CategoryManager` 是一个单例（singleton），负责缓存所有仪表盘磁贴（dashboard tiles）。它是「设置」应用中磁贴数据的权威来源。

**Source file**: `packages/apps/Settings/src/com/android/settings/dashboard/CategoryManager.java`

```java
// CategoryManager.java
public static CategoryManager get(Context context) {
    if (sInstance == null) {
        sInstance = new CategoryManager(context);
    }
    return sInstance;
}
```

其核心数据结构：

| 属性（Field） | 类型（Type） | 用途（Purpose） |
|-------|------|---------|
| `mTileByComponentCache` | `Map<Pair<String, String>, Tile>` | 包名+Activity 到 Tile 的映射 |
| `mCategoryByKeyMap` | `Map<String, DashboardCategory>` | 类别键到 DashboardCategory 的映射 |
| `mCategories` | `List<DashboardCategory>` | 所有类别（按顺序） |
| `mInterestingConfigChanges` | `InterestingConfigChanges` | 检测语言、密度、主题变化 |

### 50.7.2 类别初始化流程

类别通过 `tryInitCategories()` 在首次访问时延迟初始化：

```java
// CategoryManager.java
private synchronized void tryInitCategories(Context context, boolean forceClearCache) {
    if (!WizardManagerHelper.isUserSetupComplete(context)) {
        return;  // Don't init during setup wizard
    }
    if (mCategories == null) {
        if (forceClearCache) {
            mTileByComponentCache.clear();
        }
        mCategoryByKeyMap.clear();
        mCategories = TileUtils.getCategories(context, mTileByComponentCache);
        for (DashboardCategory category : mCategories) {
            mCategoryByKeyMap.put(category.key, category);
        }
        backwardCompatCleanupForCategory(mTileByComponentCache, mCategoryByKeyMap);
        mergeSecurityPrivacyKeys(context, mTileByComponentCache, mCategoryByKeyMap);
        sortCategories(context, mCategoryByKeyMap);
        filterDuplicateTiles(mCategoryByKeyMap);
    }
}
```

`TileUtils.getCategories()` 查询 `PackageManager`，获取所有带有 `com.android.settings.action.EXTRA_SETTINGS` 动作（action）的 Activity，并按它们声明的类别分组。

### 50.7.3 后处理步骤

加载原始磁贴后，`CategoryManager` 会应用多个后处理步骤：

```mermaid
flowchart TD
    A[TileUtils.getCategories] --> B[Build mCategoryByKeyMap]
    B --> C[backwardCompatCleanupForCategory]
    C --> D{Uses old category keys only?}
    D -- Yes --> E[Map to new category keys]
    D -- No --> F[Keep as-is]
    E --> G[mergeSecurityPrivacyKeys]
    F --> G
    G --> H{SafetyCenter enabled?}
    H -- Yes --> I[Merge SECURITY_ADVANCED + PRIVACY into MORE_SECURITY_PRIVACY]
    H -- No --> J[Keep separate]
    I --> K[sortCategories]
    J --> K
    K --> L[Sort tiles by priority then package name]
    L --> M[filterDuplicateTiles]
    M --> N[Remove duplicate ActivityTiles by component]
    N --> O[Remove duplicate ProviderTiles by description]
    O --> P[Categories ready for consumption]
```

**向后兼容性**：旧的类别键常量（Android P 之前的版本）使用 `CategoryKey.KEY_COMPAT_MAP` 映射到当前键。

**安全/隐私合并**：当 SafetyCenter 启用时，来自 `CATEGORY_SECURITY_ADVANCED_SETTINGS` 和 `CATEGORY_PRIVACY` 的磁贴会被合并到 `CATEGORY_MORE_SECURITY_PRIVACY_SETTINGS` 中。

**去重**：指向同一组件的磁贴会被移除。对于 `ProviderTile` 实例，去重基于磁贴的描述。

### 50.7.4 磁贴拒绝列表

`CategoryMixin`（由 `SettingsBaseActivity` 管理）维护一个应隐藏组件的拒绝列表（deny list）：

```java
// CategoryManager.java
public synchronized void updateCategoryFromDenylist(Set<ComponentName> tileDenylist) {
    for (int i = 0; i < mCategories.size(); i++) {
        DashboardCategory category = mCategories.get(i);
        for (int j = 0; j < category.getTilesCount(); j++) {
            Tile tile = category.getTile(j);
            if (tileDenylist.contains(tile.getIntent().getComponent())) {
                category.removeTile(j--);
            }
        }
    }
}
```

当硬件功能缺失时（例如没有 Wi-Fi 芯片、没有电池），`SettingsActivity.doUpdateTilesList()` 会使用此拒绝列表。
## 50.8 深入解析：SettingsPreferenceFragment

### 50.8.1 片段基类（Fragment Base Class）

`SettingsPreferenceFragment` 是所有显示偏好设置列表的设置页面的基类。

**源文件**：`packages/apps/Settings/src/com/android/settings/SettingsPreferenceFragment.java`

```java
public abstract class SettingsPreferenceFragment extends InstrumentedPreferenceFragment
        implements DialogCreatable, HelpResourceProvider, Indexable {
```

它继承自 `InstrumentedPreferenceFragment`，后者提供了指标/日志记录集成，并实现了：

- `DialogCreatable` —— 使用稳定 ID 托管对话框片段
- `HelpResourceProvider` —— 为溢出菜单提供帮助链接 URI
- `Indexable` —— 启用搜索索引

### 50.8.2 偏好设置高亮（Preference Highlighting）

当深层链接指向特定偏好设置（例如来自搜索结果）时，`SettingsPreferenceFragment` 使用 `HighlightablePreferenceGroupAdapter` 将其高亮显示：

目标偏好设置键通过 `EXTRA_FRAGMENT_ARG_KEY` 传递：

```java
// SettingsActivity.java
public static final String EXTRA_FRAGMENT_ARG_KEY = ":settings:fragment_args_key";
```

片段读取此键，并在视图创建时滚动到/高亮显示匹配的偏好设置。

### 50.8.3 对话框管理（Dialog Management）

`SettingsPreferenceFragment` 提供稳定的对话框托管机制。每个对话框由一个整数 ID 标识，片段使用 `SettingsDialogFragment` 管理对话框跨配置变更的生命周期。

### 50.8.4 加载状态（Loading State）

对于异步加载数据的页面，`LoadingViewController` 会在数据就绪前显示进度指示器。这避免了先显示空白屏幕然后突然出现列表的突兀体验。

### 50.8.5 RestrictedDashboardFragment

`RestrictedDashboardFragment` 增加了企业限制支持：

```java
// DevelopmentSettingsDashboardFragment.java
public DevelopmentSettingsDashboardFragment() {
    super(UserManager.DISALLOW_DEBUGGING_FEATURES);
}
```

当用户限制生效时，片段会显示管理员支持对话框或空状态消息，而不是偏好设置列表。
## 50.9 深入探讨：完整的开发者选项控制器列表

### 50.9.1 控制器注册

`DevelopmentSettingsDashboardFragment` 中的 `buildPreferenceControllers()` 方法创建了超过 100 个控制器实例。以下是源代码中完整的分类列表：

**源文件**：`packages/apps/Settings/src/com/android/settings/development/DevelopmentSettingsDashboardFragment.java`（第 706-849 行）

#### 内存与诊断
- `MemoryUsagePreferenceController` -- 显示 RAM 使用情况
- `BugReportPreferenceController` -- 提交 Bug 报告
- `BugReportHandlerPreferenceController` -- 选择 Bug 报告处理应用
- `SystemServerHeapDumpPreferenceController` -- 转储 system_server 堆
- `DevelopmentMemtagPagePreferenceController` -- 内存标记（MTE）
- `AutomaticSystemServerHeapDumpPreferenceController` -- 低内存时自动堆转储

#### 安全与启动
- `OemUnlockPreferenceController` -- 启用 OEM 引导加载程序解锁
- `Enable16kPagesPreferenceController` -- 启用 16K 页面大小（实验性）
- `LocalBackupPasswordPreferenceController` -- 桌面备份密码

#### 调试工具
- `AdbPreferenceController` -- USB 调试
- `ClearAdbKeysPreferenceController` -- 撤销 USB 调试授权
- `AdbWirelessDebuggingPreferenceController` -- 无线调试（通过 Wi-Fi 的 ADB）
- `AdbAuthorizationTimeoutPreferenceController` -- ADB 授权超时
- `LocalTerminalPreferenceController` -- 启用本地终端应用
- `LinuxTerminalPreferenceController` -- Linux 终端（Crostini 风格）
- `BugReportInPowerPreferenceController` -- 电源菜单中的 Bug 报告
- `MockLocationAppPreferenceController` -- 模拟位置提供程序
- `MockModemPreferenceController` -- 用于电话测试的模拟调制解调器
- `DebugViewAttributesPreferenceController` -- 视图属性检查
- `SelectDebugAppPreferenceController` -- 选择要调试的应用
- `WaitForDebuggerPreferenceController` -- 等待调试器附加
- `EnableGpuDebugLayersPreferenceController` -- GPU 调试层支持
- `GraphicsDriverEnableAngleAsSystemDriverController` -- 使用 ANGLE 作为系统 GPU 驱动程序
- `VerifyAppsOverUsbPreferenceController` -- 验证侧载应用
- `ArtVerifierPreferenceController` -- ART 字节码验证

#### 显示与渲染
- `PictureColorModePreferenceController` -- 宽色域
- `WebViewAppPreferenceController` -- 选择 WebView 实现
- `WebViewDevUiPreferenceController` -- WebView 开发者工具
- `CoolColorTemperaturePreferenceController` -- 冷色温
- `ForcePeakRefreshRatePreferenceController` -- 强制最高刷新率
- `ShowTapsPreferenceController` -- 屏幕触摸的视觉反馈
- `PointerLocationPreferenceController` -- 指针坐标叠加显示
- `ShowKeyPressesPreferenceController` -- 按键的视觉反馈
- `TouchpadVisualizerPreferenceController` -- 触控板输入可视化工具
- `ShowSurfaceUpdatesPreferenceController` -- 表面更新时闪烁
- `ShowLayoutBoundsPreferenceController` -- 绘制布局边界
- `ShowHdrSdrRatioPreferenceController` -- 显示 HDR/SDR 亮度比率
- `ShowRefreshRatePreferenceController` -- 当前刷新率叠加显示
- `RtlLayoutPreferenceController` -- 强制 RTL 布局方向
- `EmulateDisplayCutoutPreferenceController` -- 模拟显示屏挖孔
- `TransparentNavigationBarPreferenceController` -- 透明导航栏
- `SecondaryDisplayPreferenceController` -- 模拟辅助显示屏

#### 动画
- `WindowAnimationScalePreferenceController` -- 窗口动画速度
- `TransitionAnimationScalePreferenceController` -- 活动过渡速度
- `AnimatorDurationScalePreferenceController` -- 动画器持续时间倍率

#### GPU 分析
- `GpuViewUpdatesPreferenceController` -- GPU 绘制时闪烁视图
- `HardwareLayersUpdatesPreferenceController` -- 闪烁硬件层
- `DebugGpuOverdrawPreferenceController` -- 用颜色代码标记过度绘制区域
- `DebugNonRectClipOperationsPreferenceController` -- 非矩形裁剪调试
- `ForceDarkPreferenceController` -- 对所有应用强制深色模式
- `EnableBlursPreferenceController` -- 窗口模糊效果
- `ForceMSAAPreferenceController` -- 强制 4x MSAA 抗锯齿
- `HardwareOverlaysPreferenceController` -- 禁用硬件叠加层
- `SimulateColorSpacePreferenceController` -- 色盲模拟
- `ProfileGpuRenderingPreferenceController` -- GPU 渲染柱状图分析
- `GameDefaultFrameRatePreferenceController` -- 默认游戏帧率

#### 网络
- `WifiDisplayCertificationPreferenceController` -- Wi-Fi Display 认证模式
- `WifiVerboseLoggingPreferenceController` -- 详细 Wi-Fi 日志记录
- `WifiScanThrottlingPreferenceController` -- Wi-Fi 扫描限流
- `WifiNonPersistentMacRandomizationPreferenceController` -- 非持久 MAC
- `MobileDataAlwaysOnPreferenceController` -- 保持移动数据活跃
- `TetheringHardwareAccelPreferenceController` -- 网络共享硬件加速
- `IngressRateLimitPreferenceController` -- 网络入口速率限制

#### 蓝牙
- `BluetoothDeviceNoNamePreferenceController` -- 显示无名称设备
- `BluetoothAbsoluteVolumePreferenceController` -- 禁用绝对音量
- `BluetoothAvrcpVersionPreferenceController` -- AVRCP 版本
- `BluetoothMapVersionPreferenceController` -- MAP 版本
- `BluetoothLeAudioPreferenceController` -- LE Audio 功能开关
- `BluetoothLeAudioModePreferenceController` -- LE Audio 模式
- `BluetoothLeAudioDeviceDetailsPreferenceController` -- LE 设备信息
- `BluetoothLeAudioAllowListPreferenceController` -- LE 白名单
- `BluetoothA2dpHwOffloadPreferenceController` -- 禁用 A2DP 硬件卸载
- `BluetoothLeAudioHwOffloadPreferenceController` -- 禁用 LE Audio 硬件卸载
- `BluetoothMaxConnectedAudioDevicesPreferenceController` -- 最大连接设备数
- `BluetoothSnoopLogPreferenceController` -- HCI 嗅探日志
- `BluetoothSnoopLogFilterProfileMapPreferenceController` -- 嗅探日志 MAP 筛选器
- `BluetoothSnoopLogFilterProfilePbapPreferenceController` -- 嗅探日志 PBAP 筛选器
- `BluetoothCodecListPreferenceController` -- 音频编解码器选择
- `BluetoothSampleRateDialogPreferenceController` -- 音频采样率
- `BluetoothBitPerSampleDialogPreferenceController` -- 音频位深度
- `BluetoothQualityDialogPreferenceController` -- 音频质量
- `BluetoothChannelModeDialogPreferenceController` -- 音频声道模式
- `BluetoothHDAudioPreferenceController` -- HD Audio 开关
- `BluetoothStackLogPreferenceController` -- 蓝牙协议栈日志级别

#### NFC
- `NfcSnoopLogPreferenceController` -- NFC HCI 嗅探日志
- `NfcVerboseVendorLogPreferenceController` -- 详细 NFC 供应商日志

#### 音频
- `UsbAudioRoutingPreferenceController` -- 禁用 USB 音频路由

#### 进程管理
- `StayAwakePreferenceController` -- 充电时屏幕常亮
- `StrictModePreferenceController` -- 违规时 StrictMode 闪烁
- `KeepActivitiesPreferenceController` -- 离开时销毁活动
- `BackgroundProcessLimitPreferenceController` -- 后台进程限制
- `CachedAppsFreezerPreferenceController` -- 冻结缓存应用
- `ShowFirstCrashDialogPreferenceController` -- 首次崩溃时显示崩溃对话框
- `AppsNotRespondingPreferenceController` -- 显示后台应用的 ANR 对话框
- `NotificationChannelWarningsPreferenceController` -- 频道警告提示
- `PhantomProcessPreferenceController` -- 幽灵进程监控

#### 日志记录
- `LogdSizePreferenceController` -- 日志缓冲区大小（64K - 16M）
- `LogPersistPreferenceController` -- 重启后持久化日志
- `EnableVerboseVendorLoggingPreferenceController` -- 供应商详细日志记录
- `PrintVerboseLoggingController` -- 打印服务详细日志记录

#### 桌面与窗口管理
- `ResizableActivityPreferenceController` -- 强制活动可调整大小
- `FreeformWindowsPreferenceController` -- 自由形式窗口支持
- `DesktopModePreferenceController` -- 桌面模式
- `DesktopModeSecondaryDisplayPreferenceController` -- 辅助显示屏桌面模式
- `DesktopExperiencePreferenceController` -- 完整桌面体验
- `NonResizableMultiWindowPreferenceController` -- 多窗口中不可调整大小

#### 其他
- `AllowAppsOnExternalPreferenceController` -- 外部存储上的应用
- `ShortcutManagerThrottlingPreferenceController` -- 快捷方式速率限制
- `EnableGnssRawMeasFullTrackingPreferenceController` -- 原始 GNSS 测量
- `DefaultUsbConfigurationPreferenceController` -- 默认 USB 模式
- `OverlaySettingsPreferenceController` -- 叠加层设置
- `StylusHandwritingPreferenceController` -- 触控笔手写
- `ForceEnableNotesRolePreferenceController` -- 强制启用记事本角色
- `GrammaticalGenderPreferenceController` -- 语法性别覆盖
- `SensitiveContentProtectionPreferenceController` -- 内容敏感性
- `SharedDataPreferenceController` -- 共享存储
- `DisableAutomaticUpdatesPreferenceController` -- 禁用 OTA 更新
- `SelectDSUPreferenceController` -- 动态系统更新
- `AutofillCategoryController` -- 自动填充设置
- `AutofillLoggingLevelPreferenceController` -- 自动填充调试日志记录
- `AutofillResetOptionsPreferenceController` -- 重置自动填充状态

### 50.9.2 启用/禁用回调

当主开关切换时，每个控制器都会收到一个回调：

```java
// DevelopmentSettingsDashboardFragment.java
private void enableDeveloperOptions() {
    DevelopmentSettingsEnabler.setDevelopmentSettingsEnabled(getContext(), true);
    for (AbstractPreferenceController controller : mPreferenceControllers) {
        if (controller instanceof DeveloperOptionsPreferenceController) {
            ((DeveloperOptionsPreferenceController) controller).onDeveloperOptionsEnabled();
        }
    }
}

private void disableDeveloperOptions() {
    DevelopmentSettingsEnabler.setDevelopmentSettingsEnabled(getContext(), false);
    final SystemPropPoker poker = SystemPropPoker.getInstance();
    poker.blockPokes();
    for (AbstractPreferenceController controller : mPreferenceControllers) {
        if (controller instanceof DeveloperOptionsPreferenceController) {
            ((DeveloperOptionsPreferenceController) controller).onDeveloperOptionsDisabled();
        }
    }
    poker.unblockPokes();
    poker.poke();
}
```

`SystemPropPoker.blockPokes()` / `unblockPokes()` / `poke()` 序列确保系统属性更改被批量处理，并且所有服务都恰好被通知一次。
## 50.10 深入探究：SettingsProvider 内部原理

### 50.10.1 SettingsState 与 XML 持久化

每个命名空间（system、secure、global）均由一个 `SettingsState` 对象支持，该对象负责内存缓存和 XML 持久化。

**源文件**：`frameworks/base/packages/SettingsProvider/src/com/android/providers/settings/SettingsState.java`

关键特性：

- 设置项以 `ArrayMap<String, Setting>` 的形式存储，用于快速键值查找。
- 写入操作会被批量处理并通过 `Handler` 消息异步持久化。
- XML 文件采用带版本号的格式，支持默认值。
- 通过后备拷贝机制创建 `.bak` 文件用于崩溃恢复。

### 50.10.2 设置项键与类型

每个设置条目内部包含以下字段：

| 字段 | 描述 |
|-------|-------------|
| `name` | 设置项键（例如 "screen_brightness"） |
| `value` | 当前值（字符串形式） |
| `defaultValue` | 默认值（用于重置操作） |
| `packageName` | 最后写入此设置项的包名 |
| `tag` | 可选标签，用于选择性重置 |
| `defaultSystemSet` | 是否由系统设置（而非用户修改） |
| `id` | 自增的变更跟踪代次 ID |

### 50.10.3 代次跟踪

SettingsProvider 使用代次跟踪机制实现高效的变更检测。每个 `SettingsState` 维护一个 `currentGeneration` 计数器，每次写入时递增。客户端可以在读取请求时传入代次号，提供者会返回数据是否已变更：

```java
// In the call() method
return packageValueForCallResult(SETTINGS_TYPE_GLOBAL, name, requestingUserId,
        Context.DEVICE_ID_DEFAULT, setting, isTrackingGeneration(args));
```

客户端侧的 `Settings` 框架类利用此机制维护本地缓存。如果代次未变更，则直接使用缓存值而无需 IPC——这使得设置项读取速度极快。

### 50.10.4 广播通知

除 `ContentObserver` 之外，某些设置项的变更会触发系统级广播。例如，更改 `AIRPLANE_MODE_ON` 会触发 `ACTION_AIRPLANE_MODE_CHANGED` 广播，所有感兴趣的应用程序都会收到。

### 50.10.5 权限模型

| 命名空间 | 读取 | 写入 |
|-----------|------|-------|
| `Settings.System` | 所有应用 | `WRITE_SETTINGS`（危险权限，需用户授权） |
| `Settings.Secure` | 所有应用（仅公开键） | 签名级别或 `WRITE_SECURE_SETTINGS` |
| `Settings.Global` | 所有应用（仅公开键） | 签名级别或 `WRITE_SECURE_SETTINGS` |
| `DeviceConfig` | 系统应用 | `WRITE_DEVICE_CONFIG`（签名） |

从 Android S 开始，对非公开设置项的读取访问受到限制。提供者维护了 `sReadableSecureSettings`、`sReadableSystemSettings` 和 `sReadableGlobalSettings` 集合，用于定义哪些键是公开可读的。

### 50.10.6 第三方应用的设置项限制

为防止滥用，提供者限制了第三方应用可以向 `Settings.System` 添加的自定义设置项数量：

- 针对 API 22（Lollipop MR1）及更低版本的应用在添加自定义设置项时会收到警告。
- 针对 API 23 及更高版本的应用禁止添加自定义系统设置项。

当某个包被卸载时，该包添加的所有设置项会被自动删除。

---
## 50.11 深入解析：FeatureFactory 扩展点

### 50.11.1 架构

`FeatureFactory` 是「设置(Settings)」应用的主要原始设备制造商(OEM)扩展机制。它是一个抽象的 Kotlin 类，为每个子系统（仪表盘、搜索、指标、安全等）公开了一个提供者(provider)：

**源文件**：`packages/apps/Settings/src/com/android/settings/overlay/FeatureFactory.kt`

OEM 通过继承应用程序并让 `getFeatureFactory()` 返回自定义的 `FeatureFactory` 来重写它——不涉及资源字符串或反射（参见 50.11.3）。

### 50.11.2 可用提供者

| 提供者接口(Provider Interface) | 默认实现(Default Implementation) | OEM 可自定义(OEM Can Customise) |
|-------------------------------|----------------------------------|--------------------------------|
| `DashboardFeatureProvider` | `DashboardFeatureProviderImpl` | 磁贴绑定、图标样式 |
| `SearchFeatureProvider` | `SearchFeatureProviderImpl` | 搜索智能集成 |
| `MetricsFeatureProvider` | `MetricsFeatureProviderImpl` | 分析/日志后端 |
| `SupportFeatureProvider` | (null) | 帮助与反馈集成 |
| `SecurityFeatureProvider` | `SecurityFeatureProviderImpl` | 安全设置自定义 |
| `EnterprisePrivacyFeatureProvider` | `EnterprisePrivacyFeatureProviderImpl` | 移动设备管理(MDM)控制 |
| `AccountFeatureProvider` | `AccountFeatureProviderImpl` | 账户管理 |

### 50.11.3 工厂如何加载

不存在反射，也不存在 `config_featureFactory` 资源。`FeatureFactory` 是一个抽象的 Kotlin 类，其伴生对象(companion object)持有单例(singleton)和 `setFactory` 设置器；`SettingsApplication` 在 `attachBaseContext` 中安装具体的工厂：

```kotlin
// overlay/FeatureFactory.kt
abstract class FeatureFactory {
    // ... abstract / open provider members ...
    companion object {
        private var _factory: FeatureFactory? = null

        @JvmStatic
        val featureFactory: FeatureFactory
            get() = _factory
                ?: throw UnsupportedOperationException("No feature factory configured")

        @JvmStatic
        fun setFactory(appContext: Context, factory: FeatureFactory) {
            _appContext = appContext
            _factory = factory
        }
    }
}
```

```java
// SettingsApplication.java
@Override
protected void attachBaseContext(Context base) {
    super.attachBaseContext(base);
    FeatureFactory.setFactory(this, getFeatureFactory());
}

@NonNull
protected FeatureFactory getFeatureFactory() {
    return new FeatureFactoryImpl();
}
```

要自定义设置(Settings)，OEM 需继承 `SettingsApplication` 并重写 `getFeatureFactory()`，以返回其自己的 `FeatureFactoryImpl` 子类；所选实例即为应用内其他地方 `FeatureFactory.getFeatureFactory()` 返回的内容。
## 50.12 深入探讨：Slices 集成

### 50.12.1 设置 Slices

设置将单个偏好项以 Android **Slices**（片段）的形式暴露出来——这是一种可嵌入其他应用（如 Google 应用或快捷设置）的远程 UI 片段。

`SettingsSliceProvider`（位于 `packages/apps/Settings/src/com/android/settings/slices/`）将偏好项键映射到片段 URI：

```
content://com.android.settings.slices/action/<preference_key>
```

每个 `BasePreferenceController` 可以声明其片段类型：

```java
// BasePreferenceController.java
@Override
public Uri getSliceUri() {
    return new Uri.Builder()
            .scheme(ContentResolver.SCHEME_CONTENT)
            .authority(SettingsSliceProvider.SLICE_AUTHORITY)
            .appendPath(SettingsSlicesContract.PATH_SETTING_ACTION)
            .appendPath(getPreferenceKey())
            .build();
}
```

### 50.12.2 片段类型

| 类型 | 行为 |
|------|-----------|
| `INTENT` | 点击片段会打开设置页面 |
| `SWITCH` | 片段包含内联开关按钮 |
| `SLIDER` | 片段包含内联滑块 |
## 50.13 深入探讨：AndroidManifest

### 50.13.1 规模与权限

设置应用的 `AndroidManifest.xml` 是 AOSP 中最大的清单文件之一，超过 6000 行。它声明了：

- 150 多个 Activity（每个设置页面一个）
- 多个内容提供者（搜索、切片、生物识别）
- 服务（转储服务、设置服务）
- 广播接收器（启动、语言区域更改、软件包更改）

该应用以 `android.uid.system` 共享 UID 运行，从而获得系统级访问权限：

```xml
<manifest xmlns:android="http://schemas.android.com/apk/res/android"
    package="com.android.settings"
    coreApp="true"
    android:sharedUserId="android.uid.system">
```

它声明了一组广泛的权限，包括：

```xml
<uses-permission android:name="android.permission.WRITE_SETTINGS" />
<uses-permission android:name="android.permission.WRITE_SECURE_SETTINGS" />
<uses-permission android:name="android.permission.DEVICE_POWER" />
<uses-permission android:name="android.permission.CHANGE_CONFIGURATION" />
<uses-permission android:name="android.permission.BLUETOOTH_PRIVILEGED" />
<uses-permission android:name="android.permission.MASTER_CLEAR" />
<uses-permission android:name="android.permission.READ_PRIVILEGED_PHONE_STATE" />
<uses-permission android:name="android.permission.MANAGE_USB" />
<uses-permission android:name="android.permission.SET_TIME" />
<uses-permission android:name="android.permission.MANAGE_USERS" />
```

### 50.13.2 Activity 声明模式

每个设置页面的 Activity 都通过元数据声明，将其映射到一个 Fragment 和一个高亮菜单键：

```xml
<activity
    android:name=".Settings$DevelopmentSettingsActivity"
    android:label="@string/development_settings_title"
    android:exported="true">
    <intent-filter android:priority="1">
        <action android:name="android.settings.APPLICATION_DEVELOPMENT_SETTINGS"/>
        <category android:name="android.intent.category.DEFAULT"/>
    </intent-filter>
    <meta-data
        android:name="com.android.settings.FRAGMENT_CLASS"
        android:value="com.android.settings.development.DevelopmentSettingsDashboardFragment"/>
    <meta-data
        android:name="com.android.settings.HIGHLIGHT_MENU_KEY"
        android:value="@string/menu_key_system"/>
</activity>
```

这种模式意味着：

- 外部应用可以启动 `android.settings.APPLICATION_DEVELOPMENT_SETTINGS`
- `SettingsActivity` 读取 `FRAGMENT_CLASS` 元数据以了解应显示哪个 Fragment
- `HIGHLIGHT_MENU_KEY` 告知双面板布局应高亮哪个主页面磁贴

### 50.13.3 清单中的磁贴注入

设置应用还将其自身的磁贴注入到仪表板分类中：

```xml
<activity
    android:name=".Settings$WifiSettingsActivity"
    ...>
    <intent-filter>
        <action android:name="com.android.settings.action.EXTRA_SETTINGS"/>
        <category android:name="com.android.settings.category.ia.homepage"/>
    </intent-filter>
    <meta-data android:name="com.android.settings.order" android:value="-20"/>
    <meta-data android:name="com.android.settings.icon_tintable" android:value="true"/>
</activity>
```

`order` 元数据控制该分类中的位置。
## 50.14 深入探讨：Catalyst / 设置页面架构（SPA）

### 50.14.1 Catalyst 迁移

AOSP 正在将设置页面从传统的 `DashboardFragment` + XML 方式迁移到一种名为 **Catalyst** 的声明式架构。Catalyst 是早期基于 Compose 的 SPA（Settings Page Architecture）的继任者；两者目前仍并存于系统中，但在 Android 17 中，Catalyst 是主动迁移的目标。该迁移由 `com.android.settings.flags.catalyst`（在 `SettingsApplication.onCreate()` 中检查的主开关）和一个滚动的每季度标志（如 `catalystMigration26q2`）控制，因此只有当某个屏幕的功能标志启用时，该屏幕才会通过 Catalyst 渲染。

与将屏幕声明为 XML `PreferenceScreen` 加上一组命令式 `BasePreferenceController` 子类不同，Catalyst 将屏幕声明为一个带有 `@ProvidePreferenceScreen` 注解的单个 Kotlin 类，该类 *描述* 其偏好设置层次结构，并为其所需的行为（可用性、摘要、索引、生命周期）实现小型提供者接口。到 Android 17 时，整个代码树中大约有 230 个这样的 `*Screen.kt` 类。该模型带来了以下好处：

- 类型安全的偏好定义，取代了字符串键控的 XML
- 用于 UI、搜索索引和 AppFunctions「设备状态」界面（§50.14.8）的单一声明式事实来源
- 通过 Kotlin DSL 以编程方式组合偏好设置
- 按屏幕的功能标志门控和增量式混合模式迁移

**关键源文件**：

| 文件 | 作用 |
|------|------|
| `packages/apps/Settings/src/com/android/settings/CatalystSettingsActivity.kt` | 托管 Catalyst 屏幕的 Activity + Fragment |
| `frameworks/base/packages/SettingsLib/Metadata/src/com/android/settingslib/metadata/Annotations.kt` | `@ProvidePreferenceScreen` / `@ProvidePreferenceScreenOptions` |
| `frameworks/base/packages/SettingsLib/Metadata/src/com/android/settingslib/metadata/PreferenceScreenRegistry.kt` | 屏幕工厂的运行时注册表 |
| `frameworks/base/packages/SettingsLib/Metadata/processor/` | 生成收集器的注解处理器 |

### 50.14.2 CatalystSettingsActivity

`CatalystSettingsActivity` 是一个 Kotlin 类，扩展了 `SettingsActivity`，增加了按键绑定到偏好设置屏幕的能力：

```kotlin
// CatalystSettingsActivity.kt
open class CatalystSettingsActivity
@JvmOverloads
constructor(
    private val bindingScreenKey: String,
    private val fragmentClass: Class<out PreferenceFragment> = CatalystFragment::class.java,
) : SettingsActivity() {

    override fun isValidFragment(fragmentName: String?) = fragmentName == fragmentClass.name

    override fun getInitialFragmentName(intent: Intent?): String = fragmentClass.name

    override fun getInitialFragmentArguments(intent: Intent?): Bundle? =
        (super.getInitialFragmentArguments(intent) ?: Bundle()).apply {
            putString(EXTRA_BINDING_SCREEN_KEY, bindingScreenKey)
            putBundle(EXTRA_BINDING_SCREEN_ARGS,
                intent?.getBundleExtra(EXTRA_BINDING_SCREEN_ARGS))
        }
}
```

已有几个页面迁移到了 Catalyst：

```java
// Settings.java -- Catalyst activities
public static class FirmwareVersionActivity extends CatalystSettingsActivity {
    public FirmwareVersionActivity() {
        super(FirmwareVersionScreen.KEY);
    }
}

public static class ResetDashboardActivity extends CatalystSettingsActivity {
    public ResetDashboardActivity() {
        super(ResetDashboardScreen.KEY, ResetDashboardFragment.class);
    }
}

public static class VibrationSettingsActivity extends CatalystSettingsActivity {
    public VibrationSettingsActivity() {
        super(VibrationScreen.KEY, VibrationSettings.class);
    }
}
```

### 50.14.3 CatalystFragment

`CatalystFragment` 特意扩展了 `DashboardFragment` 而不是更简单的 `PreferenceFragment`，以便注入的磁贴和偏好设置高亮显示继续正常工作。它从 `getPreferenceScreenResId()` 返回 `0`（无 XML），并通过从 `PreferenceScreenRegistry` 中解析出的屏幕创建器以编程方式构建屏幕：

```kotlin
// CatalystSettingsActivity.kt
open class CatalystFragment : DashboardFragment() {
    override fun getPreferenceScreenResId() = 0  // No XML resource

    override fun getLogTag(): String = javaClass.simpleName

    override fun getMetricsCategory() =
        context?.let { getPreferenceScreenCreator(it) as? Instrumentable }?.metricsCategory
            ?: METRICS_CATEGORY_UNKNOWN

    override fun onCreatePreferences(savedInstanceState: Bundle?, rootKey: String?) {
        preferenceScreen = createPreferenceScreen()
        refreshDashboardTiles(logTag)
    }
}
```

### 50.14.4 混合模式

屏幕很少一次性完全切换到 Catalyst。在 **混合模式** 中，偏好设置层次结构仍然从 XML 展开，但偏好设置 *元数据*（标题、摘要、索引）来自 Catalyst `Screen`。`DashboardFragment` 通过 `isCatalystEnabled()` 对此进行控制，并且在混合模式下，它会丢弃任何其键已被 Catalyst 层次结构拥有的旧控制器，这样两层就不会同时尝试驱动同一个偏好设置：

```java
// DashboardFragment.java
private void removeControllersForHybridMode() {
    Set<String> keys = getPreferenceKeysInHierarchy();
    Iterator<AbstractPreferenceController> iterator = mControllers.iterator();
    while (iterator.hasNext()) {
        AbstractPreferenceController controller = iterator.next();
        String key = controller.getPreferenceKey();
        if (keys.contains(key)) {
            Log.i(TAG, "Remove preference controller for " + key);
            iterator.remove();
        }
    }
}
```

### 50.14.5 声明式屏幕模型

17 版本的一个决定性变化是，屏幕现在是一个 *数据声明*，而不是一个 XML 文件加上一堆控制器。Catalyst 屏幕是一个带有 `@ProvidePreferenceScreen(KEY)` 注解的 Kotlin 类，它混入了所需的各种提供者接口。`DataSaverScreen` 是一个简洁且具有代表性的示例（此处经过简化——实际类还重写了 `purpose` 和 `tags(context)`，并通过 `isIndexable` 门控可用性）：

```kotlin
// datausage/DataSaverScreen.kt
@ProvidePreferenceScreen(DataSaverScreen.KEY)
open class DataSaverScreen(context: Context) :
    PreferenceScreenMixin,
    PreferenceAvailabilityProvider,
    PreferenceSummaryProvider,
    PreferenceIndexableProvider,
    PreferenceLifecycleProvider {

    override val key get() = KEY
    override val title get() = R.string.data_saver_title
    override val icon: Int get() = R.drawable.ic_settings_data_usage

    override fun isAvailable(context: Context) =
        context.resources.getBoolean(R.bool.config_show_data_saver)

    override fun getSummary(context: Context): CharSequence? = when {
        dataSaverStore.getBoolean(DATA_SAVER_KEY) == true ->
            context.getString(R.string.data_saver_on)
        else -> context.getString(R.string.data_saver_off)
    }

    override fun getPreferenceHierarchy(context: Context, coroutineScope: CoroutineScope) =
        preferenceHierarchy(context) { +DataSaverMainSwitchPreference() }

    override fun isFlagEnabled(context: Context) =
        Flags.catalystRestrictBackgroundParentEntry()

    companion object { const val KEY = "restrict_background_parent_entry" }
}
```

有几个值得注意的点：

- **`preferenceHierarchy { }`** 是来自 `settingslib/metadata` 的 DSL；一元 `+` 运算符将子偏好设置添加到屏幕。嵌套组和子屏幕以相同方式组合，因此整个页面树就是一个表达式。
- **提供者接口是可选加入的。** 需要响应数据变化的屏幕添加 `PreferenceLifecycleProvider` 并实现 `onCreate` / `onStart` / `onResume`，接收一个 `PreferenceLifecycleContext`，它可以用来调用 `notifyPreferenceChange(key)` 并仅重新渲染受影响的行。`PreferenceAvailabilityProvider`、`PreferenceSummaryProvider` 和 `PreferenceIndexableProvider` 同样将原来控制器的方法（`isAvailable`、`getSummary`、搜索索引）折叠到屏幕类中。
- **`isFlagEnabled()`** 是每个屏幕的迁移门控。在标志翻转之前，传统的 XML + 控制器路径渲染页面；之后则由 Catalyst 接管。

### 50.14.6 从注解到运行时：处理器、收集器、注册表

`@ProvidePreferenceScreen` 具有 `SOURCE` 保留策略，因此它永远不会作为元数据进入 APK。相反，在 `frameworks/base/packages/SettingsLib/Metadata/processor/` 下的一个注解处理器在构建时扫描所有带注解的类，并生成一个 *收集器*，其名称由 `SettingsApplication` 上的 `@ProvidePreferenceScreenOptions` 注解配置：

```java
// SettingsApplication.java
@ProvidePreferenceScreenOptions(
        codegenCollector = "com.android.settings/PreferenceScreenCollector/get")
public class SettingsApplication extends Application {
```

在进程启动时，`SettingsApplication.onCreate()` 仅当主标志开启时才连接 Catalyst，将生成的工厂映射交给全局的 `PreferenceScreenRegistry`：

```java
// SettingsApplication.java
if (Flags.catalyst()) {
    PreferenceScreenRegistry.INSTANCE.setPreferenceScreenMetadataFactories(
            preferenceScreenFactories()); // returns PreferenceScreenCollector.get()
    PreferenceScreenRegistry.INSTANCE.setPreferenceUiActionMetricsLogger(
            new SettingsMetricsLogger(this));
    PreferenceBindingFactory.setDefaultFactory(new SettingsPreferenceBindingFactory());
}
```

`PreferenceScreenRegistry`（位于 `settingslib/metadata` 中）是一个 `object` 单例，持有 `preferenceScreenMetadataFactories: FixedArrayMap<String, PreferenceScreenMetadataFactory>`，以屏幕键为键。当使用 `bindingScreenKey` 启动 `CatalystSettingsActivity` 时，Fragment 在注册表中查找工厂，构建 `PreferenceScreenMetadata`，并将 `preferenceHierarchy` 具体化为实时的 `Preference` 小部件。同一个注册表还回答屏幕是否 *参数化* —— 其内容依赖于参数（特定 SIM 卡、应用或帐户）的屏幕声明 `parameterized = true`，并公开一个 `parameters(...)` 流，注册表会对其进行枚举。

这是端到端的 Catalyst 链路：

#### 从构建时注解到渲染页面的 Catalyst 屏幕流水线

```mermaid
flowchart TD
    A["@ProvidePreferenceScreen<br/>(*Screen.kt classes)"] --> B["Annotation processor<br/>(SettingsLib/Metadata/processor)"]
    B --> C["Generated PreferenceScreenCollector"]
    C --> D["SettingsApplication.onCreate()<br/>if Flags.catalyst()"]
    D --> E["PreferenceScreenRegistry<br/>(key to factory map)"]
    F["CatalystSettingsActivity<br/>(bindingScreenKey)"] --> G["CatalystFragment"]
    G --> E
    E --> H["PreferenceScreenMetadata<br/>+ preferenceHierarchy DSL"]
    H --> I["Live Preference widgets<br/>+ search index + AppFunctions metadata"]
```

### 50.14.7 实例演练：监管仪表盘

Android 17 附带了一个全新的顶层 **监管** 仪表盘（`设置 > 监管`），它原生构建在 Catalyst 之上，整合了设备上的家长监管控制。该软件包位于 `packages/apps/Settings/src/com/android/settings/supervision/`，登录页面由 `SupervisionDashboardScreen.kt` 声明：

```kotlin
// supervision/SupervisionDashboardScreen.kt
@ProvidePreferenceScreen(SupervisionDashboardScreen.KEY)
open class SupervisionDashboardScreen :
    PreferenceAvailabilityProvider,
    PreferenceScreenMixin,
    PreferenceLifecycleProvider,
    OnRoleHoldersChangedListener {
```

该屏幕整合了三个组：一个用于打开或关闭监管的主开关、一个监管功能列表（网络内容过滤器、应用商店过滤器以及由设备监管应用动态注入的功能），以及一个进入 PIN 管理的入口点（`supervision/credentialmanagement/SupervisionPinManagementScreen.kt`）。它通过 `android.app.supervision.SupervisionManager` 与框架通信，并监听 `RoleManager.ROLE_SUPERVISION`，以便在监管应用更改时，`onRoleHoldersChanged()` 重建注入的功能列表。整个功能由标志门控：`AndroidManifest.xml` 中的 Activity 带有 `android:featureFlag="android.app.supervision.flags.enable_supervision_settings_screen"`，并且屏幕根据 `Flags.enableSupervisionSettingsUiUpdates()` 进行分支，以选择旧的主开关布局或新的设置 PIN 流程。这个屏幕是展示如何在 Catalyst 时代构建全新仪表盘的良好模板：没有偏好设置 XML，没有 `DashboardFragment` 子类，只有一个声明式的 `Screen` 类加上一个扩展 `CatalystSettingsActivity` 的 Manifest Activity。

### 50.14.8 API 优先：将设置暴露给设备端代理

声明式元数据不仅用于绘制像素——它还是新的 **API 优先 / AppFunctions** 界面的事实来源，该界面允许设备端代理读取和驱动设置。相关管道位于 `packages/apps/Settings/src/com/android/settings/appfunctions/` 下，其中「设备状态」服务将每个 Catalyst 屏幕的元数据、当前值和可写性聚合到一个结构化的文档中，代理可以查询并对其执行操作。

由于屏幕已经声明了其标题、摘要、可用性、可索引状态，以及（通过 `PersistentPreference` / 注册表中的读写权限）某个值是否可以被外部调用者更改，AppFunctions 层可以在无需任何每设置的粘合代码的情况下暴露一个设置。屏幕通过将偏好设置为不可写来将其排除；高敏感度的偏好设置报告为 `writable = false`，这样代理就会事先知道它们无法更改这些设置。注册表中携带 `defaultReadPermit` / `defaultWritePermit`（`ReadWritePermit`）来设定基线策略——默认允许读取，默认禁止写入——然后每个偏好的声明会对此进行细化。

这就是为什么 Catalyst 迁移的意义超越 UI 整洁性：每个迁移的 `*Screen.kt` 从一个声明同时生成了一个渲染页面、一个搜索索引条目和一个可由代理寻址的能力。第 51 章将深入探讨 AppFunctions 和设备端代理的故事。
## 50.15 深度解析：测试「设置（Settings）」应用

### 50.15.1 测试基础架构

「设置（Settings）」应用在 `packages/apps/Settings/tests/` 下提供了一套完整的测试套件：

- **Robolectric 测试**：在主机 JVM 上运行的快速单元测试
- **Instrumentation 测试**：使用 AndroidX Test 在设备上运行的测试
- **截图测试**：针对偏好布局的视觉回归测试

### 50.15.2 测试偏好控制器（Preference Controller）

每个 `BasePreferenceController` 都设计为可独立测试：

```java
// Example test structure
@RunWith(RobolectricTestRunner.class)
public class WifiCallingPreferenceControllerTest {
    private Context mContext;
    private WifiCallingPreferenceController mController;

    @Before
    public void setUp() {
        mContext = RuntimeEnvironment.application;
        mController = new WifiCallingPreferenceController(mContext, "test_key");
    }

    @Test
    public void getAvailabilityStatus_wifiCallingSupported_returnsAvailable() {
        // Configure shadow PackageManager to report FEATURE_WIFI
        assertThat(mController.getAvailabilityStatus())
                .isEqualTo(BasePreferenceController.AVAILABLE);
    }
}
```

### 50.15.3 测试 DashboardFragment

`DashboardFragment` 提供了 `use()` 方法，可轻松检索和测试控制器：

```java
// In a fragment test
DevelopmentSettingsDashboardFragment fragment = new DevelopmentSettingsDashboardFragment();
AdbPreferenceController controller = fragment.use(AdbPreferenceController.class);
assertThat(controller).isNotNull();
```

### 50.15.4 测试搜索索引（Search Indexing）

搜索系统可通过以下检查来验证：

1. 所有可索引的 Fragment 声明了 `SEARCH_INDEX_DATA_PROVIDER`
2. 不可索引的键（Key）对应了不可用的控制器
3. XML 资源可无错误解析

```bash
# Verify search indexing via adb
adb shell content query \
    --uri content://com.android.settings/indexables_xml_res \
    --projection xmlResId,className
```

---
## 50.16 性能考量（Performance Considerations）

### 50.16.1 懒加载控制器初始化（Lazy Controller Initialisation）

偏好设置控制器（Preference controllers）在 `onAttach()` 期间通过反射（reflection）实例化，对于包含大量控制器的页面（如开发者选项有 100 多个），这一过程可能开销较大。Settings 应用通过以下方式缓解此问题：

1. 使用 `AsyncTask` 更新磁贴列表（tile list）
2. 为需要异步数据的控制器实现 `UiBlocker`
3. 对动态磁贴观察者（dynamic tile observers）使用带有 50ms 超时的 `CountDownLatch`

```java
// DashboardFragment.java
private static final long TIMEOUT_MILLIS = 50L;

private void awaitObserverLatch(CountDownLatch latch) {
    try {
        latch.await(TIMEOUT_MILLIS, TimeUnit.MILLISECONDS);
    } catch (InterruptedException e) {
        // Do nothing
    }
}
```

### 50.16.2 UI 阻塞模式（UI Blocker Pattern）

某些偏好设置需要等待异步数据才能确定其可见性。`UiBlocker` 接口标记了这些控制器：

```java
// BasePreferenceController.java
public interface UiBlocker {
}
```

`DashboardFragment` 中的 `UiBlockerController` 会隐藏所有偏好设置，直到每个 `UiBlocker` 控制器报告完成。这避免了因偏好设置逐个出现而导致的布局抖动（jarky layout changes）。

### 50.16.3 Settings Provider 缓存（Settings Provider Caching）

`Settings` 框架类维护了一个每个进程（per-process）的 LRU 设置值缓存。结合代际追踪（generation tracking），大多数 `Settings.System.getInt()` 调用无需任何进程间通信（IPC）即可完成。

### 50.16.4 偏好设置比较回调（Preference Comparison Callback）

`DashboardFragment` 在 `PreferenceManager` 上设置了一个 `SimplePreferenceComparisonCallback`，以便在偏好设置列表发生变化时实现高效的 RecyclerView 动画：

```java
// DashboardFragment.java
@Override
public void onCreate(Bundle icicle) {
    super.onCreate(icicle);
    getPreferenceManager().setPreferenceComparisonCallback(
            new PreferenceManager.SimplePreferenceComparisonCallback());
}
```

---
## 50.17 深入探讨：用于双窗格布局的活动嵌入（Activity Embedding）

### 50.17.1 架构概述

在大屏设备（平板电脑、折叠屏手机、ChromeOS）上，设置（Settings）应用会显示一种分屏布局：左侧为首页列表，右侧为所选子页面。这是通过 Jetpack WindowManager 库中的**活动嵌入（Activity Embedding）**实现的。

**源文件**：

- `packages/apps/Settings/src/com/android/settings/activityembedding/ActivityEmbeddingUtils.java`
- `packages/apps/Settings/src/com/android/settings/activityembedding/ActivityEmbeddingRulesController.java`

### 50.17.2 嵌入检测

`ActivityEmbeddingUtils.isEmbeddingActivityEnabled()` 检查设备和配置是否支持双窗格嵌入：

- 屏幕必须足够宽（基于最小宽度）
- 功能标志（feature flag）必须启用
- 设备不能处于设置向导（setup wizard）模式

该检查在多个位置进行：首页创建、片段（fragment）跳转以及深层链接（deep link）处理。

### 50.17.3 拆分配对规则

`ActivityEmbeddingRulesController` 注册了 `SplitPairRule` 对象，用于定义活动如何在分屏布局中配对：

```mermaid
flowchart LR
    A[SettingsHomepageActivity] --> B[SplitPairRule]
    B --> C[Primary: SettingsHomepageActivity]
    B --> D[Secondary: SubSettings / SettingsActivity stubs]
    C --> E[Left pane: TopLevelSettings]
    D --> F[Right pane: Sub-page fragment]
```

关键规则：

- 首页始终是主（左侧）活动
- 任何 `SubSettings` 或 `Settings.*Activity` stub 都会成为辅助（右侧）活动
- 设置了 `clearTop`，以便导航到新子页面时替换右侧窗格
- `finishSecondaryWithPrimary=true`，这样关闭首页时会同时关闭所有页面

### 50.17.4 双窗格模式下的深层链接处理

当设置接收到深层链接 intent（例如来自通知或其他应用）时，`SettingsActivity.shouldShowMultiPaneDeepLink()` 决定是否以双窗格模式显示：

```java
// SettingsActivity.java
private boolean shouldShowMultiPaneDeepLink(Intent intent) {
    if (!ActivityEmbeddingUtils.isEmbeddingActivityEnabled(this)) {
        return false;
    }
    if (!isTaskRoot() && (intent.getFlags() & Intent.FLAG_ACTIVITY_NEW_TASK) == 0) {
        return false;
    }
    if (intent.getAction() == null) {
        return false;  // Not a deep link
    }
    if (isSubSettings(intent)) {
        return false;
    }
    return true;
}
```

如果需要双窗格深层链接，`EmbeddedDeepLinkUtils.tryStartMultiPaneDeepLink()` 会通过首页活动进行跳转，以确保两个窗格均可见。

### 50.17.5 高亮混合（Highlight Mixin）

`TopLevelHighlightMixin` 管理左侧窗格中选中磁贴的视觉高亮。当右侧窗格显示子页面时，对应的首页磁贴会获得高亮背景：

```java
// TopLevelSettings.java
@Override
public boolean onPreferenceTreeClick(Preference preference) {
    if (isDuplicateClick(preference)) {
        return true;  // Prevent re-launching the same page
    }
    ActivityEmbeddingRulesController.registerSubSettingsPairRule(
            getContext(), true /* clearTop */);
    setHighlightPreferenceKey(preference.getKey());
    return super.onPreferenceTreeClick(preference);
}
```

该高亮会适应配置变化（例如旋转），并在单窗格与双窗格模式之间进行转换。

### 50.17.6 SplitInfo 回调

首页活动通过 `SplitControllerCallbackAdapter` 监听分屏布局变化：

```java
// SettingsHomepageActivity.java
private SplitControllerCallbackAdapter mSplitControllerAdapter;
private SplitInfoCallback mCallback;
```

当分屏状态发生变化（例如设备折叠/展开）时，回调会更新首页布局、图标可见性和高亮状态。

---
## 50.18 常见调试技巧

### 50.18.1 检查设置值

```bash
# Read a specific setting
adb shell settings get system screen_brightness
adb shell settings get secure enabled_accessibility_services
adb shell settings get global development_settings_enabled

# Write a setting
adb shell settings put global development_settings_enabled 1

# List all settings in a namespace
adb shell settings list system
adb shell settings list secure
adb shell settings list global

# Delete a setting
adb shell settings delete system custom_setting_key
```

### 50.18.2 启动特定设置页面

```bash
# Launch by action
adb shell am start -a android.settings.SETTINGS
adb shell am start -a android.settings.WIFI_SETTINGS
adb shell am start -a android.settings.BLUETOOTH_SETTINGS
adb shell am start -a android.settings.APPLICATION_DEVELOPMENT_SETTINGS
adb shell am start -a android.settings.DISPLAY_SETTINGS

# Launch by component
adb shell am start -n com.android.settings/.Settings\$DevelopmentSettingsActivity
adb shell am start -n com.android.settings/.Settings\$WifiSettingsActivity

# Launch a specific fragment
adb shell am start -n com.android.settings/.SubSettings \
    --es ":settings:show_fragment" \
    "com.android.settings.development.DevelopmentSettingsDashboardFragment"
```

### 50.18.3 调试磁贴注入

查看已加载的磁贴及其类别：

```bash
# Dump the Settings app state
adb shell dumpsys activity providers com.android.settings

# Check which activities have the settings action
adb shell pm query-activities -a com.android.settings.action.EXTRA_SETTINGS
```

### 50.18.4 调试搜索索引

```bash
# There is no re-index broadcast receiver in AOSP. Re-indexing is driven from the
# search UI: SearchFragment calls updateIndexAsync(), which re-indexes when the
# stored build fingerprint or locale is stale. To force a rebuild, clear the index
# database so the next search opens with an empty/stale fingerprint, then launch
# Settings search.
adb shell pm clear com.android.settings.intelligence
adb shell am start -a com.android.settings.action.SETTINGS_SEARCH

# Query the search provider directly
adb shell content query \
    --uri content://com.android.settings.intelligence.search.indexables/resource
```

### 50.18.5 监控设置变更

```bash
# Watch for settings changes in real-time
adb shell settings monitor
```

此命令会实时打印所有设置变更，显示命名空间、键名、值及调用包名。

### 50.18.6 SettingsProvider 转储

```bash
# Dump complete SettingsProvider state
adb shell dumpsys settings

# This shows:
# - All global, secure, and system settings for each user
# - Generation numbers
# - Default values
# - Package ownership
```

---
## 50.19 关键源文件参考

为便于查阅，现将本章讨论的所有关键源文件汇总如下：

| 文件 | 用途 |
|------|------|
| `packages/apps/Settings/src/com/android/settings/SettingsActivity.java` | Fragment 宿主 Activity |
| `packages/apps/Settings/src/com/android/settings/Settings.java` | 150 多个 Activity 存根类 |
| `packages/apps/Settings/src/com/android/settings/core/SettingsBaseActivity.java` | 带工具栏和 CategoryMixin 的基础 Activity |
| `packages/apps/Settings/src/com/android/settings/core/BasePreferenceController.java` | Preference 控制器基类 |
| `packages/apps/Settings/src/com/android/settings/core/gateway/SettingsGateway.java` | 用于安全的 Fragment 白名单 |
| `packages/apps/Settings/src/com/android/settings/dashboard/DashboardFragment.java` | 仪表盘 Fragment 基类 |
| `packages/apps/Settings/src/com/android/settings/dashboard/DashboardFragmentRegistry.java` | 类别键到 Fragment 的映射 |
| `packages/apps/Settings/src/com/android/settings/dashboard/DashboardFeatureProviderImpl.java` | 磁贴绑定实现 |
| `packages/apps/Settings/src/com/android/settings/dashboard/CategoryManager.java` | 单例磁贴缓存和加载器 |
| `packages/apps/Settings/src/com/android/settings/homepage/SettingsHomepageActivity.java` | 支持双面板的主页 Activity |
| `packages/apps/Settings/src/com/android/settings/homepage/TopLevelSettings.java` | 主页仪表盘 Fragment |
| `packages/apps/Settings/src/com/android/settings/development/DevelopmentSettingsDashboardFragment.java` | 开发者选项页面 |
| `packages/apps/Settings/src/com/android/settings/development/BuildNumberPreferenceController.java` | 七次点击彩蛋控制器 |
| `packages/apps/Settings/src/com/android/settings/search/BaseSearchIndexProvider.java` | 搜索索引数据提供者基类 |
| `packages/apps/Settings/src/com/android/settings/search/SettingsSearchIndexablesProvider.java` | 用于搜索索引的 ContentProvider |
| `packages/apps/Settings/src/com/android/settings/search/SearchFeatureProvider.java` | 搜索功能抽象 |
| `packages/apps/Settings/src/com/android/settings/SettingsPreferenceFragment.java` | 基础 Preference Fragment |
| `packages/apps/Settings/src/com/android/settings/deviceinfo/aboutphone/MyDeviceInfoFragment.java` | 关于手机页面 |
| `packages/apps/Settings/src/com/android/settings/activityembedding/ActivityEmbeddingUtils.java` | 双面板检测 |
| `packages/apps/Settings/src/com/android/settings/CatalystSettingsActivity.kt` | Catalyst 屏幕宿主 Activity + Fragment |
| `packages/apps/Settings/src/com/android/settings/datausage/DataSaverScreen.kt` | 典型的 `@ProvidePreferenceScreen` 示例 |
| `packages/apps/Settings/src/com/android/settings/supervision/SupervisionDashboardScreen.kt` | 监管仪表盘（Catalyst） |
| `packages/apps/Settings/src/com/android/settings/development/desktopexperience/DesktopExperiencePreferenceController.java` | 桌面体验开发者开关 |
| `frameworks/base/packages/SettingsLib/Metadata/src/com/android/settingslib/metadata/Annotations.kt` | `@ProvidePreferenceScreen` 注解 |
| `frameworks/base/packages/SettingsLib/Metadata/src/com/android/settingslib/metadata/PreferenceScreenRegistry.kt` | 运行时屏幕工厂注册表 |
| `packages/apps/Settings/res/xml/top_level_settings.xml` | 主页 XML 布局 |
| `frameworks/base/packages/SettingsProvider/src/com/android/providers/settings/SettingsProvider.java` | 设置内容提供者 |
| `frameworks/base/packages/SettingsProvider/src/com/android/providers/settings/SettingsState.java` | 按命名空间存储的设置数据 |

---
## 50.20 动手实践：添加自定义设置页面

本部分将逐步引导你为「设置」应用添加一个完整的自定义设置页面，涵盖从 XML 定义到偏好控制器，再到搜索集成。

### 50.20.1 步骤 1：定义偏好设置 XML

创建一个新的 XML 偏好设置屏幕。在此示例中，我们将构建一个包含开关和列表偏好的「自定义实验室」页面：

```xml
<!-- res/xml/custom_lab_settings.xml -->
<?xml version="1.0" encoding="utf-8"?>
<PreferenceScreen
    xmlns:android="http://schemas.android.com/apk/res/android"
    xmlns:settings="http://schemas.android.com/apk/res-auto"
    android:title="@string/custom_lab_title">

    <SwitchPreferenceCompat
        android:key="custom_lab_feature_toggle"
        android:title="Enable Lab Feature"
        android:summary="Toggles the experimental lab feature"
        settings:controller="com.android.settings.development.CustomLabToggleController"/>

    <ListPreference
        android:key="custom_lab_mode"
        android:title="Lab Mode"
        android:summary="%s"
        android:entries="@array/custom_lab_mode_entries"
        android:entryValues="@array/custom_lab_mode_values"
        settings:controller="com.android.settings.development.CustomLabModeController"/>

    <Preference
        android:key="custom_lab_info"
        android:title="Lab Information"
        android:summary="Displays information about the custom lab"
        android:selectable="false"/>

</PreferenceScreen>
```

### 50.20.2 步骤 2：创建 DashboardFragment

创建一个扩展 `DashboardFragment` 的新 Fragment：

```java
// src/com/android/settings/development/CustomLabFragment.java
package com.android.settings.development;

import android.app.settings.SettingsEnums;
import android.content.Context;
import com.android.settings.R;
import com.android.settings.dashboard.DashboardFragment;
import com.android.settings.search.BaseSearchIndexProvider;
import com.android.settingslib.search.SearchIndexable;

@SearchIndexable
public class CustomLabFragment extends DashboardFragment {

    private static final String TAG = "CustomLabFragment";

    @Override
    protected int getPreferenceScreenResId() {
        return R.xml.custom_lab_settings;
    }

    @Override
    protected String getLogTag() {
        return TAG;
    }

    @Override
    public int getMetricsCategory() {
        return SettingsEnums.PAGE_UNKNOWN;  // Use a proper enum in production
    }

    public static final BaseSearchIndexProvider SEARCH_INDEX_DATA_PROVIDER =
            new BaseSearchIndexProvider(R.xml.custom_lab_settings);
}
```

### 50.20.3 步骤 3：创建偏好设置控制器

创建一个用于读取/写入设置的开关控制器：

```java
// src/com/android/settings/development/CustomLabToggleController.java
package com.android.settings.development;

import android.content.Context;
import android.provider.Settings;
import com.android.settings.core.TogglePreferenceController;

public class CustomLabToggleController extends TogglePreferenceController {

    private static final String SETTING_KEY = "custom_lab_feature_enabled";

    public CustomLabToggleController(Context context, String preferenceKey) {
        super(context, preferenceKey);
    }

    @Override
    public int getAvailabilityStatus() {
        return AVAILABLE;
    }

    @Override
    public boolean isChecked() {
        return Settings.System.getInt(mContext.getContentResolver(),
                SETTING_KEY, 0) == 1;
    }

    @Override
    public boolean setChecked(boolean isChecked) {
        return Settings.System.putInt(mContext.getContentResolver(),
                SETTING_KEY, isChecked ? 1 : 0);
    }

    @Override
    public int getSliceHighlightMenuRes() {
        return 0;  // Not used in Slices
    }
}
```

### 50.20.4 步骤 4：在 SettingsGateway 中注册

将 Fragment 添加到 `SettingsGateway.java` 的 `ENTRY_FRAGMENTS` 数组中，以便 `SettingsActivity` 能够接受它：

```java
// SettingsGateway.java
public static final String[] ENTRY_FRAGMENTS = {
    // ... existing entries ...
    CustomLabFragment.class.getName(),
};
```

### 50.20.5 步骤 5：创建 Activity 存根

在 `Settings.java` 中添加一个内部类：

```java
// Settings.java
public static class CustomLabActivity extends SettingsActivity { /* empty */ }
```

### 50.20.6 步骤 6：在 AndroidManifest.xml 中声明

添加带有指向该 Fragment 的元数据（metadata）的 Activity 声明：

```xml
<activity
    android:name="Settings$CustomLabActivity"
    android:label="@string/custom_lab_title"
    android:exported="true">
    <intent-filter android:priority="1">
        <action android:name="android.settings.CUSTOM_LAB_SETTINGS"/>
        <category android:name="android.intent.category.DEFAULT"/>
    </intent-filter>
    <meta-data
        android:name="com.android.settings.FRAGMENT_CLASS"
        android:value="com.android.settings.development.CustomLabFragment"/>
    <meta-data
        android:name="com.android.settings.HIGHLIGHT_MENU_KEY"
        android:value="@string/menu_key_system"/>
</activity>
```

### 50.20.7 步骤 7：从系统设置中添加链接

为了使新页面可访问，在现有的 XML 屏幕（例如 `res/xml/system_dashboard_fragment.xml`）中添加一个偏好设置：

```xml
<Preference
    android:key="custom_lab"
    android:title="@string/custom_lab_title"
    android:summary="@string/custom_lab_summary"
    android:fragment="com.android.settings.development.CustomLabFragment"/>
```

### 50.20.8 步骤 8：使其可搜索

步骤 2 中添加的 `@SearchIndexable` 注解和 `SEARCH_INDEX_DATA_PROVIDER` 字段已经足够。编译时注解处理器会将此 Fragment 包含在搜索索引中。

要验证，你可以查询索引：

```bash
adb shell content query \
  --uri content://com.android.settings.intelligence.search.indexables/resource \
  | grep custom_lab
```

### 50.20.9 完整生命周期图

```mermaid
flowchart TD
    A[User navigates to System > Custom Lab] --> B[SettingsActivity.onCreate]
    B --> C[getMetaData: FRAGMENT_CLASS = CustomLabFragment]
    C --> D[isValidFragment: check SettingsGateway]
    D --> E[switchToFragment: CustomLabFragment]
    E --> F[CustomLabFragment.onAttach]
    F --> G[Parse custom_lab_settings.xml]
    G --> H[Instantiate CustomLabToggleController via reflection]
    H --> I[Instantiate CustomLabModeController via reflection]
    I --> J[onCreatePreferences: inflate XML]
    J --> K[displayPreference: bind controllers to screen]
    K --> L[updatePreferenceStates: read current values]
    L --> M[User sees Custom Lab page]
    M --> N{User toggles switch}
    N --> O[CustomLabToggleController.setChecked]
    O --> P[Settings.System.putInt]
    P --> Q[ContentResolver.notifyChange]
    Q --> R[Other observers notified]
```

### 50.20.10 测试你的自定义页面

在模拟器上运行「设置」应用：

```bash
# Build and flash
m Settings -j$(nproc)
adb install -r $OUT/system/priv-app/Settings/Settings.apk

# Launch the custom page directly
adb shell am start -n com.android.settings/.Settings\$CustomLabActivity

# Or via the action
adb shell am start -a android.settings.CUSTOM_LAB_SETTINGS

# Verify the setting is written
adb shell settings get system custom_lab_feature_enabled
```

你也可以通过打开「设置」、点击搜索栏并输入「Lab」来测试搜索集成。如果搜索索引已刷新，自定义偏好设置应出现在结果中。

### 50.20.11 进阶：向主页添加磁贴

要将你的页面作为磁贴注入主页，你需要修改 `res/xml/top_level_settings.xml` 以添加一个 `HomepagePreference`：

```xml
<com.android.settings.widget.HomepagePreference
    android:fragment="com.android.settings.development.CustomLabFragment"
    android:icon="@drawable/ic_custom_lab"
    android:key="top_level_custom_lab"
    android:order="50"
    android:title="@string/custom_lab_title"
    android:summary="@string/custom_lab_summary"
    settings:highlightableMenuKey="@string/menu_key_custom_lab"
    settings:controller="com.android.settings.development.CustomLabHomepageController"/>
```

并在 `DashboardFragmentRegistry` 中注册类别映射：

```java
PARENT_TO_CATEGORY_KEY_MAP.put(
    CustomLabFragment.class.getName(), "com.android.settings.category.custom_lab");
```

### 50.20.12 进阶：通过 FeatureFactory 实现 OEM 自定义

OEM 无需派生（fork）即可通过提供自定义的 `FeatureFactory` 来定制「设置」应用。该工厂提供了特定功能的提供者：

```
packages/apps/Settings/src/com/android/settings/overlay/FeatureFactory.kt
```

关键的扩展点包括：

| 提供者 | 用途 |
|--------|------|
| `DashboardFeatureProvider` | 自定义磁贴绑定逻辑 |
| `SearchFeatureProvider` | 自定义搜索索引 |
| `MetricsFeatureProvider` | 自定义分析 |
| `SecurityFeatureProvider` | 自定义安全设置 |
| `SupportFeatureProvider` | 自定义支持/帮助集成 |
| `EnterprisePrivacyFeatureProvider` | MDM 集成 |

OEM 通过继承 `SettingsApplication` 并重写 `getFeatureFactory()` 返回自定义的 `FeatureFactoryImpl` 来安装其自定义工厂；应用随后在 `attachBaseContext` 期间调用 `FeatureFactory.setFactory(this, getFeatureFactory())`：

```java
// In an OEM SettingsApplication subclass
@Override
protected FeatureFactory getFeatureFactory() {
    return new MyOemFeatureFactoryImpl();
}
```

---
## 总结

「设置（Settings）」应用是 AOSP 中架构最丰富的应用之一。它的分层设计——从作为基础的 `SettingsBaseActivity`，到 `DashboardFragment` 的「磁贴（tile）」注入系统，再到 `SettingsProvider` 的键值存储——展示了如何在 Android 组件模型之上构建复杂的用户界面，同时保持对 OEM 和第三方开发者的可扩展性。

关键要点：

1. **SettingsActivity** 是一个通用的「Fragment 主机（fragment host）」，通过 `EXTRA_SHOW_FRAGMENT` 路由到正确的页面，并通过 `SettingsGateway` 验证 Fragment。

2. **DashboardFragment** 将静态的 XML 偏好设置与来自 `CategoryManager` 的动态注入磁贴合并，支持第三方和 OEM 设置的集成。

3. **PreferenceControllers** 将每个设置的逻辑——可用性、显示、点击处理、搜索索引和「Slice（切片）」支持——封装到一个可测试的类中。

4. **SettingsProvider** 将所有设置存储为 XML 键值文件，具有三个命名空间（`System`、`Secure`、`Global`），其作用域和权限级别不同。`call()` API 是读写操作的快速路径。

5. **搜索索引** 在构建时（注释处理）和运行时（动态原始数据、不可索引键过滤）工作，使每个偏好设置都能通过「设置智能（Settings Intelligence）」被发现。

6. **双窗格布局** 通过 Activity Embedding 实现，允许设置应用使用 Jetpack WindowManager 库中的 `SplitPairRule` 提供针对平板优化的体验。

7. **开发者选项** 受到「点击七次版本号」复活节彩蛋、凭据验证和可选的生物识别身份验证的保护——这是一个为暴露强大调试工具而设计的分层安全模型。

8. **CategoryManager** 是磁贴数据的权威单例，在磁贴到达 UI 之前，执行向后兼容的键映射、安全/隐私合并、排序和去重。

9. **FeatureFactory** 提供了一种干净的 OEM 扩展机制，允许供应商自定义搜索、指标、支持和安全提供程序，而无需分支 Settings 源码树。

10. **Slices** 将单个设置暴露为可远程嵌入的 UI 组件，使系统界面（如快速设置和 Google 应用）能够内联显示设置控件。

11. **Catalyst** 是 Android 17 中 XML + 控制器的声明式继任者：一个屏幕是一个单一的、带有 `@ProvidePreferenceScreen` 注解的 `*Screen.kt` 类，其 `preferenceHierarchy { }` 声明同时驱动 UI、搜索索引和「应用功能（AppFunctions）」代理表面。一个构建时注释处理器将这些屏幕收集到 `PreferenceScreenRegistry` 中，每个屏幕在迁移标志之后才会生效，新的仪表盘（如 Supervision）原生地构建在此之上。

下一章将讨论 AI、AppFunctions 和计算机控制——Android 如何将应用能力暴露给设备端 AI，并让代理代表用户驱动系统。