# 附录 C：为什么 AOSP 不在公共框架 API 中采用 Kotlin

AOSP 的新读者很快会注意到一个不对称现象：Kotlin 在系统树的上层随处可见——SystemUI、Settings、Launcher3、CTS 的部分模块——但应用编译时所依赖的公共框架 API 仍然是用 Java 定义的。本附录列出了造成这种不对称的约束条件。它不是立场声明，也不预测情况何时或是否会改变。它收集了工程事实：Kotlin 允许在哪里使用，不允许在哪里使用，决定这种差异的二进制合约（binary contract），以及执行该合约的工具链。阅读后，你应该能查看 `frameworks/base/` 中的任何类，并预测该位置使用 Kotlin 源码是没有风险的，还是会造成问题。本附录最终推导出的规则很简单：从该类出发向外追溯到最近的 API 边界。如果边界是 `current.txt` 成员、`@SystemApi`、模块库导出（module-library export），或任何应用或厂商代码链接到的内容，则冻结（freeze）适用，该处的 Kotlin 源码会带来 kotlinc 发射（emission）风险。如果边界是进程内（intra-process）的，并且与框架同步重新编译——例如 `LocalServices` 接口、binder 服务端存根、SystemUI 内部——则 Kotlin 是安全的。本附录中使用的“公共 API”的精确定义，请参见标题为“公共 API 合约”的章节。

本附录按从头到尾的顺序组织，但各节可以独立查阅。工程核心部分为“Java/Kotlin ABI 差距”与“工具链锁定”；周边章节描述了冻结的范围，将其扩展到厂商和 Mainline 表面，并盘点了 Kotlin 已在平台内部安全存在的位置。

关于来源说明：每个具体的文件路径、行数和工具名称均来自直接检查 AOSP 检出副本。本附录中引用的约 6.5 万行或约 75 万行数据是在某个时间点测量的，会随着系统树的演变而有所变动；论证所依赖的是数量级。
## 不对称性（Asymmetry）

查看不对称性最清晰的方式是统计文件数量。Kotlin 和 Java 源码在整个代码树中共存，但集中出现在截然不同的位置。对 AOSP 检出目录执行 `find` 命令后得到以下清单。

| 路径 | Kotlin 文件数 | 备注 |
|------|--------------|------|
| `frameworks/base/packages/SystemUI/` | 7,846 | 重度使用者；系统 UI 外壳及快速设置 |
| `packages/apps/Settings/` | 1,576 | 设置应用，应用层代码 |
| `cts/` | 925 | 兼容性测试套件（Compatibility Test Suite） |
| `packages/apps/Launcher3/` | 949 | 启动器应用 |
| `frameworks/base/services/` | 237 | 全部位于权限子系统 |
| `frameworks/base/core/` | 35 | 应用调用的 API 表面层 |
| `frameworks/base/`（总计） | 10,461 | 所有子目录之和 |
| `frameworks/base/` Java 总计 | 17,871 | 对比参考点 |

表中两个数字对本附录内容起到关键作用。

第一个是 35。`frameworks/base/core/` 是构成公开 Android SDK 的 `android.*` 类所在的位置。该目录仅包含 35 个 Kotlin 文件（而 Java 文件有数万个），这最直接地体现了策略——公开 API 表面绝大部分是用 Java 定义的。

第二个是 237。`frameworks/base/services/` 是 `system_server` 及其托管的数十个系统服务的主目录。237 个 Kotlin 文件听起来像是实质性采用，但需要看它们具体分布在何处。`frameworks/base/services/` 下的每个生产（非测试）Kotlin 文件都位于权限访问子树 `frameworks/base/services/permission/java/com/android/server/permission/access/` 内。主要服务——如 `ActivityManagerService`、`PackageManagerService`、`WindowManagerService`、输入管道、显示管道——仍然是 Java。

本附录所关注的「公开 API」由 metalava 生成并验证的三个签名文件定义：

- `frameworks/base/core/api/current.txt` —— 规范的公开 Android SDK 签名。树内副本约 6.5 万行，4 MB，采用 metalava 的「签名格式：6.0」。
- `frameworks/base/services/api/current.txt` —— 向进程内调用方暴露的系统服务 API 表面。
- 位于 `frameworks/base/*/api/` 下的对应 `system-current.txt` 和 `module-lib-current.txt` 文件，它们分别定义了 `@SystemApi` 表面（对使用平台密钥签名的平台组件可见）和模块库表面（对 Mainline 模块在编译时可见）。

这些签名文件是语言无关的文本。其中没有任何内容依赖于实现源代码是用 Java 还是 Kotlin 编写的——但正如本附录其余部分所示，它们所描述的 JVM 签名从两种语言中生成时，稳定性并不相同。

在进入图表之前值得记录的第二个观察：清单并未说明 Kotlin 在 `frameworks/base/` 中「不安全」，而是说 Kotlin 在公开 API 表面中「不存在」。`frameworks/base/core/` 中有 35 个 Kotlin 文件，`frameworks/base/services/` 中有 237 个——这些文件可以被编译、发布和运行。安全与不安全的界限贯穿具体类，而非目录。`frameworks/base/core/` 中从未出现在 `current.txt` 里的 Kotlin 类，只是碰巧位于包含 API 的目录中的内部代码。分类的依据是 metalava 是否将该类纳入签名文件，而不是它在源码树中的位置。

第三个观察：方向性不对称。SystemUI 和设置应用在依赖关系图中「位于」框架的「下游」——它们消费公开 API 表面，但不对其做贡献。它们使用 Kotlin 的自由度不受约束，因为没有任何东西依赖它们的内部类形状。相比之下，框架「位于」它们「上游」：框架的类是应用和厂商代码所链接的，其自由度以二进制稳定性为代价。同样的 Kotlin 源码模式在 SystemUI 中无风险，但在 `frameworks/base/core/java/android/` 中则带有风险。

在整个 AOSP API 表面层中 Kotlin 被允许使用的位置。

```mermaid
graph TB
    subgraph PublicAPI["Public API surface"]
        PA["android.* classes<br/>frozen for SDK lifetime<br/>Java only"]
    end
    subgraph SystemAPI["@SystemApi surface"]
        SA["@SystemApi classes<br/>frozen per Mainline cadence<br/>Java only"]
    end
    subgraph ModuleLib["module_lib surface"]
        ML["Inter-module APIs<br/>Java only"]
    end
    subgraph Hidden["Internal / @hide"]
        H["Hidden APIs<br/>Java + Kotlin OK"]
    end
    subgraph Impl["Implementation"]
        S["services, system apps,<br/>CTS, support libs<br/>Java + Kotlin OK"]
    end

    PA --> H
    SA --> H
    ML --> H
    H --> S
```

该图并非构建时依赖关系图，而是一张语言自由度地图。每个更高的盒子自我约束为 Java，以防止其下方使用的语言泄露出来。`android.*` 中的某个类最终可能调用服务中的 Kotlin 实现，但调用经由 Binder 接口或管理器类外观，后者的签名是 Java 形状的。方法暴露给应用的那个点，正是 Kotlin 停止之处。
## 公共 API 契约

AOSP 中的「公共 API（Public API）」有一个精确的定义：它是 `frameworks/base/core/api/current.txt`（以及相邻的 `system-current.txt`、`module-lib-current.txt`、`test-current.txt`）中列出的类成员集合。该文件是人类可读的文本。其开头几行如下：

```
// Signature format: 6.0
package android {

  public final class Manifest {
    ctor public Manifest();
```

每个条目都是一个完全解析的 JVM 签名：包名、修饰符、返回类型、参数类型、异常。文件中没有 Kotlin 关键字，因为该格式早于 Kotlin，旨在描述运行时所见内容，而非源代码级开发人员所写内容。

条目的形式值得细究。类声明嵌套在 `package` 块内，每个成员声明为单独一行，包含：

- 可见性（`public`、`protected`）。
- 按固定顺序排列的修饰符（`static`、`final`、`abstract`、`synchronized`、`native`、`default`）。
- 返回类型，使用包名限定。
- 成员名称。
- 对于方法：参数列表，每个参数指定类型和名称。
- 对于方法：可选的 `throws` 子句，列出受检异常。

该格式在某些地方对空白敏感（每个成员以与其嵌套深度匹配的前导空格开头），但除此之外具有生成产物的规律性。差异工具可以轻松显示两个快照之间的变化，这一点很重要，因为几乎所有框架变更都会经过 `m update-api` 工作流，并产生一个文本差异，由 API 委员会逐成员审查。

存在多个并行的签名表面（surface）——公共 API（`current.txt`）、`@SystemApi`（`system-current.txt`）、Mainline 使用的模块库表面（`module-lib-current.txt`）、以及 `@TestApi`（`test-current.txt`）——还有每个子系统的文件，例如 `frameworks/base/services/api/current.txt`。它们都采用相同的格式。每个表面由 **metalava** 生成，该工具位于 `tools/metalava/`，是一个 Kotlin 工具，通过 PSI（用于 Kotlin）和 Turbine（用于 Java）读取框架源代码，并输出语言无关的签名文本。构建时会重新运行 metalava，将生成的快照与检入的 `current.txt` 进行比较，任何偏差都会导致构建失败；有意的添加通过 `m update-api` 以及 API 委员会对文本差异的审查进行。

框架类如何成为公共 API 契约的一部分。

```mermaid
flowchart LR
    SRC[".java framework class<br/>frameworks/base/core/java/android/..."]
    MET["metalava<br/>tools/metalava/"]
    SIG["api/current.txt<br/>signature snapshot"]
    SDK["prebuilts/sdk/N/public/<br/>android.txt + android.jar"]
    APP["App build<br/>compileSdk = N"]
    OEM["OEM device<br/>frozen at SDK N"]

    SRC --> MET
    MET --> SIG
    SIG --> SDK
    SDK --> APP
    SIG --> OEM
```

一旦 API 作为特定 SDK 版本的一部分发布，其签名就永远冻结。每个 SDK 版本都会将表面快照保存到 `prebuilts/sdk/<N>/public/api/android.txt` 中，并将应用程序编译时使用的桩 JAR 固定在 `prebuilts/sdk/<N>/public/android.jar`。删除条目、更改参数或返回类型，或更改未修改的文本条目背后的 JVM 签名，都算作破坏性变更。

设备在制造时固化了 SDK 级别，这决定了“永远稳定”的承诺。在 SDK 30 上发布的手机，四年或五年后仍将运行 SDK 30（对于 OEM 的长寿命设备来说时间更长）。针对 `compileSdk = 30` 的应用必须继续在该设备上安装和运行。OEM 无法通过发布 kotlinc 升级或元数据格式更新来修复平台二进制契约中的回归，因为原始设备的运行时类加载器才是定义兼容性的因素。

这个窗口——从首次发布到实际在用的最晚时间，大约十年——是 `current.txt` 中每个成员必须存续的时间跨度。API 委员会在批准每个新方法时都会应用这个跨度，一旦签名发布，就无法撤销。
## Java/Kotlin ABI 差异

兼容性问题并非 Kotlin 缺乏特性，而是从 Kotlin 源码到 JVM 签名的映射具有 Java 映射所不具备的自由度。kotlinc 编译器、Kotlin 元数据格式以及 Kotlin 标准库都可能演化。当它们变化时，一个未修改的源码类的 JVM 可见签名可能发生偏移。对于与 kotlinc 同步重新编译的内部代码，这是不可见的。但对于冻结的公开表面，每一次偏移都是一次二进制破坏。

本节将详细说明映射不稳定的具体特性表面。

### `@JvmOverloads` 与默认参数重载冻结

Kotlin 允许函数为参数声明默认值。从一个源码声明开始：

```kotlin
fun openFile(path: String, mode: Int = 0, encoding: String = "UTF-8"): File
```

如果没有注解，kotlinc 会发出一个单独的 JVM 方法：

```
openFile(Ljava/lang/String;ILjava/lang/String;)Ljava/io/File;
```

Java 调用方必须传递所有三个参数。使用 `@JvmOverloads` 后，编译器会合成额外的重载——每个重载对应尾部带默认值参数的每次截断：

```
openFile(Ljava/lang/String;)Ljava/io/File;
openFile(Ljava/lang/String;I)Ljava/io/File;
openFile(Ljava/lang/String;ILjava/lang/String;)Ljava/io/File;
```

在公开表面，这引发了两种不同的冻结问题。首先，合成重载的集合由参数顺序决定：改变源码中的顺序会改变合成的签名。其次，默认值被编码为 `$default` 合成辅助方法（例如 `openFile$default`），编译器将其插入字节码。这些辅助方法的存在和形态是 Java 调用方所见的二进制表面的一部分。从公开类中移除 `@JvmOverloads` 会静默删除多个 JVM 方法，并破坏所有已编译的调用方。在末尾添加新参数（即使有默认值）会向重载集追加新条目，但重新排序现有参数会重命名它们。

在编写本附录时编译的注释确认，`@JvmOverloads` 在 AOSP 中唯一的用法位于 `frameworks/base/services/tests/displayservicetests/`——测试工具文件如 `TestUtils.kt`、`PersistentDataStoreTestUtils.kt`、`DisplayDeviceConfigTestUtils.kt` 和 `ClamperTestUtils.kt`。没有生产服务使用它。原因很简单：AOSP 中的生产 Kotlin 只调用 Java，从不反向调用。平台中没有需要合成重载的 Java 调用方。

### `@JvmStatic` 与 `Companion.foo()` 和 `Foo.foo()` 的选择

Kotlin 的 `companion object` 持有在 Kotlin 内部看起来像静态成员的成员（`MyClass.foo()`），但在 JVM 上作为合成内部 `Companion` 类的实例方法发出。没有 `@JvmStatic` 时：

```kotlin
class Foo {
    companion object {
        fun bar() = 42
    }
}
```

Java 可见的签名是：

```
public final class Foo
public static final class Foo$Companion
    public final int bar()
public static final Foo$Companion Foo.Companion
```

Java 调用方编写 `Foo.Companion.bar()`。使用 `@JvmStatic` 注解会在外部类上添加一个静态副本：

```kotlin
class Foo {
    companion object {
        @JvmStatic fun bar() = 42
    }
}
```

```
public final class Foo
    public static final int bar()
public static final class Foo$Companion
    public final int bar()
```

现在 `Foo.bar()` 在 Java 中也可用。该决策在 `current.txt` 中可见，因为两个方法都是公开表面的一部分。一旦发布，两者都不能移除。

AOSP 中 `@JvmStatic` 的使用模式证实了不对称性：在 `frameworks/base/services/` 中的每个命中都在 `services/tests/` 子树内，其中 JUnit 运行器（Java）需要调用 Kotlin 测试伴生对象上声明的 `@BeforeClass`/`@AfterClass` 方法。来自 `ApexUpdateTest.kt` 的具体示例：

```kotlin
@JvmStatic
@BeforeClassWithInfo
fun initApexHelper(testInformation: TestInformation) {
    apexInstallHelper = ApexInstallHelper(testInformation)
}
```

生产 Kotlin 避免使用 `@JvmStatic`，因为平台中没有东西会从 Java 调用这些 Kotlin 方法。公开 API 代码，根据定义，必须能够被 Java 应用调用——因此公开 Kotlin 类中的每个静态工厂或常量都必须提交到这些发出形态之一并冻结它。

### `@JvmName` 名字修饰

Kotlin 允许源码级函数名与 JVM 级方法名不同：

```kotlin
@JvmName("safeOpen")
fun open(path: String): File
```

Kotlin 调用方编写 `open(path)`。Java 调用方编写 `safeOpen(path)`。在 JVM 上，只存在 `safeOpen`。移除 `@JvmName` 注解（或更改其参数）会重命名 Java 代码链接到的符号。在公开表面，这对于每个已针对旧名称编译的应用来说都是一次硬破坏。

`@JvmName` 也会在开发者未注解的地方隐式应用。顶层 Kotlin 函数编译到以源文件名命名的合成类中（例如 `Utils.kt` 变成 `UtilsKt`）。类名可以使用 `@file:JvmName("Utils")` 自定义。框架的 API 表面契约无法表示“重命名合成类”而不破坏针对旧名称解析的应用。

### `suspend` 函数与 JVM 签名中的 `Continuation`

源码中的 `suspend` 函数：

```kotlin
suspend fun load(): Result
```

变成 JVM 方法，其签名附加了 `kotlin.coroutines.Continuation` 参数：

```
load(Lkotlin/coroutines/Continuation;)Ljava/lang/Object;
```

返回类型被擦除为 `Object`，因为协程机制异步传递结果。对于内部 Kotlin 调用方，源码级签名是关键；编译器隐藏了转换。对于 Java 调用方，唯一可见的是 JVM 签名——包括 `Continuation`、擦除的返回类型、以及异常被包装到 `kotlin.Result` 装箱的方式。

这带来了两个稳定性问题。首先，`kotlin.coroutines.Continuation` 是 Kotlin 标准库类型。其包名、方法名以及它所期望的运行时语义必须在 JVM 级别保持冻结。其次，将 `suspend` 降低为 `Continuation` 是 kotlinc 的实现选择。过去的 Kotlin 版本考虑过其他降低方式（状态机 vs CPS 风格，不同的装箱策略）。未来 kotlinc 因任何原因调整降低方式都可能改变未更改源码声明的 JVM 签名。

目前没有公开的 Android API 暴露 `suspend`。AndroidX 中基于协程的 API 位于框架 SDK 之上，作为单独的构件发布，其中 suspend 签名可以随着 AndroidX 构件的版本节奏演化。

### `inline` 函数暴露源码字节码

Kotlin 中的 `inline` 函数不仅仅是给优化器的提示；它是一个契约，函数体将在每个调用点内联。Kotlin 将其用于 `reified` 类型参数（要求类型在调用点可见，不被擦除）以及性能敏感的 lambda 接受 API。

对二进制稳定性的影响是，`inline` 函数的编译后字节码——其体中的每条指令，包括对私有辅助方法的引用——被复制到每个调用方的类文件中。如果框架声明了一个 `inline fun`，并且源码体在 SDK 版本之间发生变化，针对旧版本编译的应用仍然包含旧的内联体。相反，如果框架需要修复 `inline` 函数中的错误，只有新重新编译的调用方才能看到修复。

对于将编译后的应用分发到数十亿设备的平台来说，“只有每次调用方重新编译时才应用修复”是不可行的。Java 没有等价物：`static final` 方法可以在实现处重定向，但 JVM 通过运行时类加载器解析它们。Kotlin 的 `inline` 函数更接近于 C++ 头文件中定义的模板，而不是 Java 方法，并且适用于 Java 方法的冻结语义不适用于内联的 Kotlin 体。

### 值类/内联类与参数签名名字修饰

Kotlin 值类（以前称为内联类）在编译时包装单个底层值，并在调用边界处解包：

```kotlin
@JvmInline
value class UserId(val value: Long)

fun grantAccess(user: UserId)
```

`grantAccess` 的 JVM 发出不是 `grantAccess(LUserId;)V`。它被修饰了：kotlinc 将参数形状的哈希值插入方法名，以避免与 `UserId` 和 `Long` 擦除为相同签名的重载冲突：

```
grantAccess-{hash}(J)V
```

确切的修饰方案——什么被哈希，什么字符分隔原始名称和哈希，合成构造函数如何交互——已经在 Kotlin 版本中不断改进。冻结的公开 API 不能容忍修饰方案的变化，也不能容忍开发者无意中添加的重载扰乱了现有方法的哈希值。

### `Result<T>` 在 JVM 上的名字修饰

`kotlin.Result<T>` 是一个值类。任何返回 `Result<Foo>` 的函数都会受到与其他返回值类函数相同的名字修饰：

```kotlin
fun fetch(): Result<Data>
```

在 JVM 级别变成类似 `fetch-{hash}()Ljava/lang/Object;` 的形式。在调用边界处看到的 Java 类型是 `Object`，因为 `Result` 通过擦除进行装箱。直接使用 Java 消费返回 `Result` 的 Kotlin API 充其量是尴尬的。

官方的 Kotlin 指南是 `Result` 不应出现在公开的 Java 可见 API 中。对于内部需要 Kotlin 调用方互操作的代码，`Result` 很方便。对于必须可被 Java 调用的公开表面，它是不可行的。

### 伴生对象 `INSTANCE` 静态字段

Kotlin 的 `object`（在顶层声明，不是作为伴生对象）编译成一个类，带有一个静态 `INSTANCE` 字段：

```kotlin
object UriRegistry {
    fun lookup(scheme: String): Class<*>? = ...
}
```

变成：

```
public final class UriRegistry
    public static final UriRegistry INSTANCE
    public final Class<?> lookup(String)
```

Java 调用方编写 `UriRegistry.INSTANCE.lookup("content")`。`INSTANCE` 字段是二进制表面的一部分。在 Kotlin 源码中重命名 `object` 会重命名该类；重构单例（例如，拆分为每个用户 ID 键控的映射）会删除 `INSTANCE` 字段。两者对于任何已编译的 Java 调用方都是破坏性变更，并且它们作为必须在 SDK 生命周期内存活的字段条目出现在 `current.txt` 中。

伴生对象 `INSTANCE` 访问器（为任何 `class Foo { companion object { ... } }` 生成的 `Foo.Companion` 字段）具有相同的属性。它们是公开字段，二进制表面必须保留。

### `data class` 合成与 `componentN` 访问器

Kotlin 的 `data class` 会触发编译器在声明的字段旁边合成一组固定的成员：

```kotlin
data class Point(val x: Int, val y: Int)
```

在 JVM 级别大致变成：

```
public final class Point
    public Point(int x, int y)
    public final int getX()
    public final int getY()
    public final int component1()
    public final int component2()
    public final Point copy(int x, int y)
    public static Point copy$default(Point, int, int, int, Object)
    public boolean equals(Object)
    public int hashCode()
    public String toString()
```

每个合成成员都是二进制表面的一部分。`componentN` 访问器支持 Kotlin 解构声明（`val (x, y) = point`）；它们按参数位置编号。在源码中重新排序字段会重命名这些组件：之前是 `component1` 的变成 `component2`。`copy` 方法接受与构造函数相同的参数；在末尾添加新字段会向 `copy` 追加一个参数，并保持 `copy$default` 合成辅助方法；重新排序字段再次破坏使用命名参数 `copy` 的已编译调用方。

一个公开的 `data class` 必须承诺其字段顺序、`componentN` 编号、`copy` 重载集以及合成的 `equals`/`hashCode` 语义在 SDK 生命周期内保持不变。这比 Java 的 `record`（仅保证规范访问器名称和 `equals`/`hashCode` 契约）有更多约束，也比手工编写的 Java 类（开发者选择哪些成员存在）有更多约束。

### 顶层函数与 `Kt` 合成类

Kotlin 允许函数和属性位于文件顶层，在任何类之外：

```kotlin
// File: PathUtils.kt
package android.os

fun normalizePath(path: String): String = ...
const val PATH_SEPARATOR = "/"
```

kotlinc 将其编译成一个合成类，其名称是文件名后附加 `Kt`：

```
public final class PathUtilsKt
    public static String normalizePath(String)
    public static final String PATH_SEPARATOR
```

类名是二进制表面的一部分。重命名源文件会重命名该类；`@file:JvmName("PathUtils")` 会覆盖后缀。对于 Java 调用方，静态方法可以作为 `PathUtilsKt.normalizePath(...)`（如果设置了 JvmName，则为 `PathUtils.normalizePath(...)`）访问。对于 Kotlin 调用方，合成类是不可见的——他们直接导入函数。

框架中的公开顶层函数会提交到一个在源码中不存在的类名。重命名文件会静默破坏已编译的 Java 调用方。拆分文件会将合成类拆分为两个合成类，同样破坏调用方。Java 没有等价物：Java 中的每个静态方法都位于开发者命名的类上，因此类标识是源码级决策的一部分。

### 引导类路径共享强制每个应用使用一个 stdlib 版本

以上所有内容描述了单个 Kotlin 源码声明如何产生一组 JVM 产物——签名、辅助方法、修饰名称、元数据 blob——框架必须冻结这些。在签名形状之下还有第二个二进制稳定性问题：Android 运行时模型将公开框架 API 加载到设备上每个应用共享的类加载器中，而公开的 Kotlin API 将强制 `kotlin-stdlib.jar` 也进入该共享类加载器。

框架的公开 API 作为 `framework.jar`（加上相邻的 jar，如 `services.jar`、`framework-graphics.jar`、`framework-location.jar`、`ext.jar`、`telephony-common.jar`）位于设备的**引导类路径**上。组成由 Soong 通过 `PRODUCT_BOOT_JARS` 配置，默认集在 `build/make/target/product/default_art_config.mk:38` 定义——`framework-minus-apex`、`ext`、`telephony-common`、`framework-graphics`、`framework-location` 以及每个 APEX 的 jar（ART、conscrypt、i18n 等）。在设备启动时，ART 会将这些 jar 预编译为启动映像，zygote 进程将其加载到其地址空间中。

`com.android.internal.os.ZygoteInit.preloadClasses()` 在 `frameworks/base/core/java/com/android/internal/os/ZygoteInit.java:284` 读取 `/system/etc/preloaded-classes` 文本文件，并急切地初始化每个命名的类，以便在应用派生之前，启动映像的类对象、静态字段和 JIT 编译代码驻留在 zygote 的堆中。之后启动的每个应用进程都是从该 zygote 派生而来，并直接继承已解析的类对象——`android.app.Activity` 在 zygote 和每个应用中实际上是同一个类对象，无需每个应用加载步骤。

应用特定代码位于一个类加载器之下。安装的 APK 由 `dalvik.system.PathClassLoader`（`libcore/dalvik/src/main/java/dalvik/system/PathClassLoader.java:44`）加载，其父加载器是引导类加载器。`ClassLoader.loadClass()`（`libcore/ojluni/src/main/java/java/lang/ClassLoader.java:622`）遵循标准的父类优先委托：它先调用 `parent.loadClass(name)`（第 630 行），然后才调用自己的 `findClass()`（第 642 行）。任何在 BOOTCLASSPATH 中解析的类名都会覆盖应用 APK 中同名的类。

对于 Java，这没有问题。框架对 `java.*` 和 `javax.*` 的传递依赖本身是 JDK 严格版本化核心的一部分，在 OpenJDK 下演化，具有明确的 JLS 兼容性保证，并且即使应用想提供自己的 `java.util.HashMap` 也不可能——类加载器委托会将每个解析交回给平台副本，这是设计使然。对于 Kotlin，这是核心症结。公开表面上的 `suspend` 函数会引入 `kotlin.coroutines.Continuation`。返回 `Result<T>` 的方法会引入 `kotlin.Result`。即使是普通 Kotlin 编写的类也会发出一个 `@kotlin.Metadata` 注解，当应用在类上调用 `Foo::class` 时，Kotlin 反射层会读取该注解。所有这些类型都位于 `kotlin-stdlib.jar` 中。

目前的已验证状态：AOSP 中没有引导类路径 jar 链接 `kotlin-stdlib`。`external/kotlinc/Android.bp:59` 将 `kotlin-stdlib` 声明为预构建 jar 的 `java_import`，但依赖它的模块是非引导的——SystemUI 的插件和共享子项目显式设置 `static_kotlin_stdlib: false` 以保持自己的 stdlib 内部到其 APK 中，而不是提升为共享状态。在引导类路径 jar 内运行的 Kotlin 代码（system_server 的部分和框架服务的其他部分，参见下面的“Kotlin 已经在 AOSP 中的位置”）编译成在公开边界上不持有任何 Kotlin 类型的 JVM 签名，因此没有 `kotlin-stdlib` 引用到达共享类加载器。

添加第一个公开的 Kotlin 签名会逆转这一点。暴露 `Result<T>` 返回类型、`suspend` 参数，甚至只是一个带有 Kotlin 元数据的公开顶层函数合成 `Kt` 类的框架 jar 必须链接 `kotlin-stdlib`，并且该 `kotlin-stdlib` 必须作为引导类路径的一部分提供。从 zygote 派生的每个应用进程将从引导类路径解析 `kotlin.Result`、`kotlin.coroutines.Continuation` 以及元数据格式类型——而不是从应用自身 APK 中捆绑的版本。

这比 Java 的类比更具破坏性，因为 Kotlin 在版本稳定性谱系中的位置。今天的应用通常附带不同版本的 `kotlin-stdlib`——针对 Kotlin 1.6 编译的库与 Kotlin 2.0 的应用代码在同一个 APK 中，使用 R8/D8（位于 `prebuilts/r8/r8.jar`）将合并结果最小化到 APK 的 `classes.dex` 中。父类优先委托意味着设备上引导类路径的 `kotlin-stdlib` 胜出，无论应用 Gradle 构建选择了哪个版本。如果设备的 `kotlin-stdlib` 比应用的旧，应用链接到的方法可能缺失，运行时出现 `NoSuchMethodError`；如果更新，并且可空性或泛型签名收紧，应用的编译调用点可能无法通过字节码验证。应用开发者无法在 APK 内部解决，因为解析发生在其类加载器之上。

AOSP 中解决此类冲突的唯一现有先例是类加载器命名空间隔离。WebView 在单独的 zygote 中运行——`WebViewZygote` 位于 `frameworks/base/core/java/android/webkit/WebViewZygote.java:32`——因此 WebView APK 的传递依赖不必与主 zygote 的预加载类集共存。代价是第二个 zygote 进程、两个进程接触的每个共享库的第二个副本，以及一个显式的跨 zygote 契约，规定哪些类是可共享的。为“使用 Kotlin”的应用复制该模式意味着要么每个 stdlib 版本都有一个 zygote（系统在派生时无法预测），要么进行运行时类加载器重写，让每个应用在看到自己的 `kotlin-stdlib` 的同时仍从引导类路径解析 `android.*`——这两者目前都不存在。

Java 方法签名稳定性 vs. Kotlin 元数据固定。

```mermaid
flowchart TB
    subgraph Java["Java public API"]
        JS["public void foo(int)"]
        JM["JVM signature<br/>foo(I)V"]
        JC["javac version<br/>does not change<br/>emitted signature"]
        JS --> JM --> JC
    end
    subgraph Kotlin["Kotlin public API"]
        KS["public fun foo(x: Int = 0)"]
        KM["JVM signatures<br/>foo(I)V<br/>foo()V (synthetic)<br/>+ kotlin.Metadata"]
        KC["kotlinc version + Kotlin<br/>metadata format must<br/>both stay frozen"]
        KS --> KM --> KC
    end
```

该图中的对比是工程难题的核心。对于 Java，单个源码声明映射到单个、定义良好的 JVM 签名，并且 `javac` 版本不会改变该映射。对于 Kotlin，单个源码声明映射到一组 JVM 产物——签名、合成辅助方法、修饰名称、`Continuation` 参数、值类哈希、以及 Kotlin 反射和工具层解析以重建源码级语义的 `kotlin.Metadata` 注解 blob。该组的形态取决于 kotlinc 版本、元数据格式版本以及源码使用的互操作注解。要像冻结 Java API 那样冻结 Kotlin 公开 API，该机制中的每一部分都需要声明为二进制契约——kotlinc 不能演化其中任何一个而不破坏已编译的调用方。而且，正如上面的引导类路径部分所示，该契约将从框架自身的签名扩展到设备共享类加载器将强制每个使用 Kotlin 的应用使用的 `kotlin-stdlib` 版本。
## 工具链锁定

「公共 API 合约」中描述的签名合约由 Java 形态的工具链强制实施。即使个别工具恰好用 Kotlin 编写，其输入和输出格式也是为 Java/JVM 签名模型设计的。

**Metalava** 位于 `tools/metalava/`。它本身是一个 Kotlin 工具——其子模块中共有 657 个 `.kt` 文件。metalava 用 Kotlin 编写却运行在 Java 形态的 API 上，这是约束的一部分，而非矛盾：metalava 可以消费 Kotlin 源码来生成签名，但签名*格式*（定义在 `tools/metalava/FORMAT.md`）没有专门用于 Kotlin 特定构造的语法。在 `current.txt` 中无法写出 `suspend`、`inline`、`value class` 或 `data class`。使用这些特性的 Kotlin 源文件要么被扁平化为其 JVM 可见的投影（丢失源级语义），要么被 API lint 拒绝。

这种扁平化具有信息性。Metalava 拥有统一的 `Item` 模型——类是一个 `Item`，方法是一个 `Item`，字段是一个 `Item`——并且该模型故意设计为语言无关。PSI 前端（读取 Kotlin 源码）和 Turbine 前端（读取 Java 源码）都生成相同形状的 Item。当 metalava 发出签名时，它遍历这些 Item 并按格式规范写入。一个 Kotlin `data class Foo(val x: Int)` 被 PSI 前端读取，然后投影为等价的 Java 声明：一个带有 final 字段风格访问器 `getX`、一个合成的构造函数以及 `equals`/`hashCode`/`toString`/`copy`/`componentN` 簇的类。签名文件显示的是投影，而非源码。永久冻结的合约就是这投影；源码是实现细节。

这也意味着，只要 Kotlin 成员不属于公共表面，内部的 Kotlin 源码变更——比如重构 `data class` 以添加新字段、拆分密封层次结构、重命名顶层函数——不会出现在 `current.txt` 中。Metalava 只包含它视为 `public` 或 `protected` 且未标注 `@hide` 的成员。`frameworks/base/core/` 中 35 个 Kotlin 文件的绝大多数符合 `@hide` 或包级私有，因此它们存在但对 API 检查不可见。

metalava 模块布局展示了关注点分离：

- `tools/metalava/metalava/` —— 主要工具入口点。
- `tools/metalava/metalava-model/` —— 抽象 API 模型，独立于任何语言前端。
- `tools/metalava/metalava-model-psi/` —— Kotlin 源码前端（使用 JetBrains PSI）。
- `tools/metalava/metalava-model-source/` —— 通用基于源码的模型。
- `tools/metalava/metalava-model-text/` —— 文本（签名文件）前端，用于 `current.txt` 的往返。
- `tools/metalava/metalava-model-turbine/` —— 基于 Turbine 的 Java 前端。
- `tools/metalava/metalava-reporter/` —— 问题报告子系统。
- `tools/metalava/metalava-testing/` —— 测试工具。
- `tools/metalava/stub-annotations/` —— 用于生成桩的注解 jar。

文本模型是规范模型。PSI 和 Turbine 的存在是为了给它提供数据。未来的 Kotlin 感知公共 API 将需要一个文本模型，能够表达并往返它允许出现在公共表面上的每个 Kotlin 构造。

**文档生成**。平台参考文档流水线运行 Doclava（历史 Javadoc 派生工具）和 Dackka（较新的 Kotlin 感知文档工具）。Dackka 理解 Kotlin 源码，但生成的文档页面描述的是 Kotlin API 的 Java 投影——因为应用开发者在调用平台时在 IDE 中看到的正是这个投影。一个 Kotlin `data class` 在文档中会显示其合成的 `equals`、`hashCode`、`toString`、`copy` 和 `componentN` 方法，每个都单独列出，因为 Java 调用者看到的就是这样。只有当阅读者处于 Kotlin 模式时，文档才能显示源码级别的 Kotlin 形状；底层合约仍然是 JVM 投影。

**隐藏 API 强制**是 Java 形态工具链的第二大支柱。拒绝列表维护在 `frameworks/base/boot/hiddenapi/` 下的纯文本文件中：

- `hiddenapi-unsupported.txt` —— 完全屏蔽的 API。
- `hiddenapi-unsupported-packages.txt` —— 整个包被屏蔽的表面。
- `hiddenapi-max-target-o.txt` —— 针对 SDK O 或更早版本的 API（传统屏蔽）。
- `hiddenapi-max-target-p.txt` —— 针对 SDK P 或更早版本的 API。
- `hiddenapi-max-target-q.txt` —— 针对 SDK Q 或更早版本的 API。
- `hiddenapi-max-target-r-loprio.txt` —— 针对 R 或更早版本的 API，低优先级。

一个被屏蔽的 Kotlin 扩展函数显示为 `Lcom/example/UtilsKt;->extensionMethod(Lcom/example/Receiver;)V`，而不是其 Kotlin 源码签名。这些文件中的每一行都是 JVM 描述符，形式为 `Lpackage/Class;->method(Lpackage/Type;)Lpackage/Return;`。该格式与 `dexdump`、ART 运行时检查以及所有内省编译后类文件的工具使用的格式相同。Kotlin 源码编译成 JVM class 文件，因此 Kotlin 代码可以通过这些描述符访问——但描述符使用的是 kotlinc 发出的形状，而非源码级别的 Kotlin 名称。

构建系统将源文本文件合并为单个生成的 CSV：

- `out/soong/hiddenapi/hiddenapi-flags.csv` —— 构建时产物，约 75 万行。每行是一个成员描述符加上标志列表（`public-api`、`sdk`、`system-api`、`test-api`、`blocked` 等）。
- `prebuilts/runtime/appcompat/hiddenapi-flags.csv` —— 为应用兼容性检查而发布的预构建副本（约 51 MB）。

生成文件中的示例行：

```
Landroid/Manifest$permission;-><init>()V,public-api,sdk,system-api,test-api
Landroid/Manifest$permission;->ACCEPT_HANDOVER:Ljava/lang/String;,public-api,sdk,system-api,test-api
Landroid/Manifest$permission;->ACCESSIBILITY_MOTION_EVENT_OBSERVING:Ljava/lang/String;,blocked,test-api
```

该 CSV 在运行时加载到 ART 中。当应用调用 `Manifest.permission.ACCESSIBILITY_MOTION_EVENT_OBSERVING` 时，运行时检查这些标志。`blocked` 会触发硬异常；各种 `max-target-*` 标志触发较软的警告或版本门控屏蔽。粒度是按描述符的。一个 Kotlin API 如果为每个源码声明发出多个描述符（来自 `@JvmOverloads` 的重载、`Companion` 访问器加上 `@JvmStatic` 投影、值类 mangled 名称加上 unmangled 擦除回退），那么要在该 CSV 中表达相同的源码级别意图，就需要成倍增加条目。

**jarjar 规则**。多个框架模块在构建期间重写其依赖的类名，以避免与应用可见的类冲突。这些规则声明在 `.jarjar` 文件中，由 jarjar 工具处理。Kotlin 元数据注解（`kotlin.Metadata`）嵌入了对原始类名的字符串引用——如果将 `kotlin.collections.MapsKt` 重写为 `com.android.internal.kotlin.collections.MapsKt` 的 jarjar 重写，将与元数据 blob 不匹配，并在运行时破坏 Kotlin 反射。Java 没有等效的内嵌元数据；针对 Java 的 jarjar 是直接的文本重写。

**`@SystemApi` 和 `@UnsupportedAppUsage`** 由 metalava 和隐藏 API 工具链处理。`@SystemApi` 为平台签名调用者扩大表面；对应的 `system-current.txt` 是其冻结签名。`@UnsupportedAppUsage` 是框架代码用来标记应进入隐藏 API CSV（带有特定 max-target 标志）的成员的注解——这些注解的 Kotlin 等价物需要同时有一个 Kotlin 源码级别的注解类型和一个 metalava 规则，以正确将注解投影到生成的 CSV 中。

注解本身带有微妙的约束。`@SystemApi` 接受客户端类型参数（`MODULE_LIBRARIES`、`PRIVILEGED_APPS`、`MODULE_APPS`），用于门控哪些下游消费者可以看到该成员。Metalava 读取这些参数并将成员路由到适当的签名表面；路由错误的注解会泄漏到错误的 `current.txt` 中，构建的 `m checkapi` 步骤会捕获泄漏。对于 Java 源码，注解处理是明确的：注解位于声明上，metalava 读取 AST 节点，路由发生。对于 Kotlin 源码，metalava 必须通过 Kotlin 源码前端得出相同结论——任何未来的 Kotlin 注解如果具有源码级别的形状（文件级别注解、目标类扩展、具有非平凡保留语义的可重复注解），都需要在 `tools/metalava/.../ExtractAnnotations.kt` 中的 metalava 注解提取逻辑中得到显式支持。

`out/soong/hiddenapi/hiddenapi-flags.csv` 产物是上述所有输入的合并点：源码 `.txt` 拒绝列表、`@SystemApi` 成员资格、`@UnsupportedAppUsage` 注解以及公共 API 桩描述符都通过 Soong 流入一个以描述符为键的表。同样的机制供应 `prebuilts/runtime/appcompat/hiddenapi-flags.csv`，即旧运行时在应用兼容回退期间查询的预构建副本。任何对描述符形状、标志词汇或 Kotlin 成员到描述符映射方式的更改都会经过这条流水线。
## OEM、供应商和 Mainline 约束

公共 API 约定并非系统中唯一的冻结点。两个相邻的层面——供应商分区（vendor partition）和 Mainline 模块——将“永久稳定”属性扩展到更多层级。

**供应商分区冻结**。当 OEM 设备以 SDK 级别 N 启动时，供应商分区是根据该级别冻结的系统 API（system-API）和模块库（module-library）表面构建的。同一设备后续的 OS 升级（在 Project Treble 的框架-供应商分离框架内）必须保持与现有供应商分区的二进制兼容性。系统 API 表面作为框架（内部允许 Java + Kotlin，外部表现为 Java 形态）与供应商代码（通常为 C++，有时为 Java）之间的二进制契约。`@SystemApi` 类上的 Kotlin 发射偏移会破坏每个针对先前形态编译的设备的供应商分区。

**Mainline APEX 模块**是第二个冻结点。Mainline 模块是一个 APEX 包，包含通过 Play Store 更新而非完整系统 OTA 交付的平台组件。其架构文档位于 `system/apex/docs/README.md`（支持文档位于 `system/apex/tests/README.md` 和 `system/apex/shim/README.md`）。每个 Mainline 模块声明一个 `min_sdk_version`，并针对该 SDK 级别的模块库表面进行编译。APEX 构建规则位于 `build/soong/apex/apex.go` 和 `build/soong/android/apex.go`，两者共同强制 APEX 文件不依赖于其声明 SDK 下限之外的符号。

一个通过 Play Store 更新交付到五年旧设备的 Mainline 模块，仍然必须针对该设备冻结的模块库表面解析其引用的每个符号。如果框架在 SDK N 和 SDK N+3 之间引入了新的 Kotlin 形态的公共方法，那么 SDK N 的设备将没有该方法。该 Mainline 模块要么必须声明更高的 `min_sdk_version`（失去覆盖范围），要么保持 Java 形态（不损失任何东西）。

**kotlinc 发布节奏 vs. AOSP 节奏**。Soong 的 Kotlin 集成硬绑定了一个特定的 kotlinc 版本。构建的预构建 kotlinc 位于 `external/kotlinc/`，版本信息记录在 `external/kotlinc/build.txt`：

```
2.2.0-release-294
```

该绑定通过 Soong 的编译器标志管道强制执行：

- `build/soong/java/kotlin.go` — 定义 `kotlinc` 调用的 Ninja 规则、kotlin-jar 快照和增量编译。
- `build/soong/java/kotlin_test.go` — 这些规则的单元测试。
- `build/soong/java/config/kotlin.go` — 声明 Soong 用于查找 kotlinc 组件的变量（`external/kotlinc/bin/kotlinc`、`external/kotlinc/lib/kotlin-stdlib.jar`、`external/kotlinc/lib/kotlin-compiler.jar`、Compose 插件、kapt、jvm-abi-gen）。

同一配置文件禁止调用者覆盖 `-no-jdk`、`-no-stdlib` 或 `-language-version`。平台决定要编译的 Kotlin 语言版本；单个模块不能选择更新或更旧的版本。kotlinc JVM 使用 `-J-Xmx8192M` 调用，以处理一次性编译平台所有 Kotlin 模块的堆压力。

固定的 kotlinc 版本是耦合问题的根源。AOSP 选择一个版本，在整个树中验证它，然后发布。使用该 kotlinc 编译的公共 API 会发出该版本产生的 JVM 签名。将 kotlinc 升级到更新版本（为了 Compose 更新、为了平台内部需要的 Kotlin 语言特性、为了安全修复）可能会改变任何公共 Kotlin 类的发射签名。目前对此风险的解决方案是保持公共类为 Java 形态。这样风险就不会出现。

对于内部 Kotlin（服务、SystemUI、设置、应用），kotlinc 的固定是没问题的。当 kotlinc 升级时，所有内部代码都会重新编译。冻结的工件是公共存根（public stubs）和隐藏 API CSV；两者都会作为 kotlinc 升级的一部分重新生成，并且在升级落地之前，API 和隐藏 API 检查会验证这些更改。

一个具体体现节奏问题的方式是，假设框架向 `android.os.SomeClass` 添加了一个 Kotlin 公共方法。该方法随 SDK 级别 N 发布，由 kotlinc 2.2.0 编译。位于 `prebuilts/sdk/N/public/api/android.txt` 的冻结工件记录了 kotlinc 2.2.0 产生的 JVM 签名。设备以 SDK N 启动，并将该工件烘焙到其存根 jar 中。一年后，AOSP 选择 kotlinc 2.4.0 以启用新的 Compose 特性。如果 kotlinc 2.4.0 对相同源代码类的发射产生了不同的 JVM 签名——即使是轻微的、由于不透明的名称修饰原因——那么针对 SDK N 存根编译的应用将无法在运行新框架的设备上解析该方法。框架要么必须保持旧的 kotlinc 发射形态固定（违背升级目的），要么提供一个兼容性垫片（shim），将新形态转发到旧形态（增加表面积）。Java 没有这两个问题，因为 `javac` 没有影响发射签名的特性版本。

供应商端镜像的 kotlinc 问题是，供应商分区通常在设备启动时构建一次，并且在设备的生命周期内不会重新构建。链接到框架 Kotlin API 的供应商服务会嵌入 kotlinc-N 发射。当框架通过 OS 升级更新到 kotlinc N+1 时，供应商分区仍然期望 kotlinc-N 发射。框架无法重新编译供应商分区。Java 完全避免了这一点；公共表面上的 Kotlin 会创建一个新的冻结轴（kotlinc 发射形态），而当前供应商分区契约中没有对应的轴。

Mainline 的情况更尖锐，因为 Mainline 模块的发布频率高于 OS。今天构建的 Mainline APEX 目标是 `min_sdk_version` 为（例如）Android 11。它必须在 SDK 11 或更高版本的每台设备上运行。如果框架在 SDK 12 引入了 Kotlin 公共 API，并且 Mainline 模块想要使用它，那么该模块要么：

1. 将其 `min_sdk_version` 提高到 12（失去对旧设备的覆盖范围）。
2. 使用运行时反射有条件地调用该 API（违背编译时类型检查）。
3. 继续使用等效的 Java API。

选项 3 是阻力最小的路径，这正是上述清单所显示的：Mainline 模块在其入口点采用 Java 形态，即使其内部实现是 Kotlin。

历史背景也很重要。Project Treble 正式确定了框架-供应商分离，并且系统 API 表面被改造成跨该分离的稳定契约。Mainline 倡议正式确定了框架-模块分离，并且在系统 API 之上添加了模块库表面，以便为模块提供受控的模块间契约。每个新的冻结轴都伴随着明确的签名管理、明确的工具链支持和明确的测试基础设施。将“Kotlin 发射形态”添加为第四个冻结轴需要相应的工作——而这尚未完成。

关于 APEX 格式和更新流程的更多背景信息，请参阅仓库根目录下的[第 54 章 — Mainline 模块](54-mainline-modules.md)。
## Kotlin 在 AOSP 中已存在的部分

Kotlin 在平台中的角色虽大但局部化。在「不对称性」中引入的清单可进一步扩展，加入每个位置所扮演的角色：

| 路径 | Kotlin 文件数 | 角色 |
|------|--------------|------|
| `frameworks/base/packages/SystemUI/` | 7,846 | 系统 UI 外壳：锁屏、通知、快捷设置、状态栏、系统栏、Compose 用于 UI |
| `packages/apps/Settings/` | 1,576 | 设置应用 |
| `packages/apps/Launcher3/` | 949 | Launcher 主屏幕和最近任务 |
| `cts/` | 925 | 兼容性测试套件（CTS）（测试中可自由使用 Kotlin） |
| `frameworks/base/services/` | 237 | 全部位于 `services/permission/` 内，外加测试；没有其他系统服务使用生产环境 Kotlin |
| `frameworks/base/core/` | 35 | 在框架内部零散使用；未暴露在公共 API 表面 |
| `tools/metalava/` | 657 | 签名工具本身是 Kotlin 编写 |

在 `frameworks/base/services/` 内部，生产环境 Kotlin 集中在 Android 13 引入的权限访问子系统中。三个代表性文件展示了具体形态：

**`AccessCheckingService.kt`** —  
`frameworks/base/services/permission/java/com/android/server/permission/access/AccessCheckingService.kt`，323 行。这是新权限栈的入口类。它扩展 `SystemService`，向 `LocalServices` 注册管理器接口，并通过 `getState { ... }` 作用域辅助函数暴露其状态。相关片段：

```kotlin
@Keep
class AccessCheckingService(context: Context) : SystemService(context) {
    @Volatile private lateinit var state: AccessState
    private val stateLock = Any()
    ...
    override fun onStart() {
        appOpService = AppOpService(this)
        permissionService = PermissionService(this)
        ...
        LocalServices.addService(AppOpsCheckingServiceInterface::class.java, appOpService)
        LocalServices.addService(PermissionManagerServiceInterface::class.java, permissionService)
```

它是安全的 Kotlin 代码，因为它向外部调用者呈现的每个接口——`AppOpsCheckingServiceInterface`、`PermissionManagerServiceInterface`、`AppFunctionAccessServiceInterface`——都是注册到 Java 类型服务注册表中的 Java 接口。其他系统代码调用这些 Java 接口，永远不会看到 Kotlin 类。该服务的 binder 表面（在 `IPermissionManager.aidl` 等中定义）是 AIDL，由其构造方式可知是 Java 类型的。

内部实现则毫不掩饰地采用 Kotlin 惯用风格。文件底部附近：

```kotlin
@OptIn(ExperimentalContracts::class)
internal inline fun <T> getState(action: GetStateScope.() -> T): T {
    contract { callsInPlace(action, InvocationKind.EXACTLY_ONCE) }
    return GetStateScope(state).action()
}
```

这一行声明使用了三个在公共表面上都会成为问题的 Kotlin 特性：带接收者的函数类型（`GetStateScope.() -> T`），Java 中无对应物；一个带有类似 `reified` 的 lambda 参数的 `inline` 函数，该 lambda 会被内联到每个调用者的字节码中；以及来自 `kotlin.contracts` 的实验性 `contract` API（需主动启用，且仅限源码级别）。该函数是 `internal` 的，包是 `com.android.server.permission.access`（仅服务端），且唯一调用者来自同一包中的其他 Kotlin 类。这三个有问题的特性在此处都无问题，因为边界是同一子系统内的 Kotlin 内部。

对比一下，如果 `getState` 位于公共 Java 表面上，同样的模式将不得不如何表达。`inline` 函数将不得不变成普通方法（失去内联优势）。带接收者的函数类型将不得不变成显式的 `GetStateScope` 参数。`contract` 则没有对应物。结果会比 Kotlin 原始版本或等效的 Java 设计更丑陋且更慢——这正是团队选择将实现保留为 Kotlin 而边界保留为 Java 的原因之一。

**`AccessPolicy.kt`** —  
`frameworks/base/services/permission/java/com/android/server/permission/access/AccessPolicy.kt`，527 行。`AccessPolicy` 类索引了一个 `SchemePolicy` 实现映射，并将按方案的工作委托给子类。相关声明：

```kotlin
class AccessPolicy
private constructor(
    private val schemePolicies: IndexedMap<String, IndexedMap<String, SchemePolicy>>
)
```

并在文件后面声明了一个抽象的 `SchemePolicy` 基类。抽象类加子类的模式纯粹是内部实现：`AppIdPermissionPolicy`、`DevicePermissionPolicy`、`AppIdAppOpPolicy`、`PackageAppOpPolicy` 和 `AppIdAppFunctionAccessPolicy` 都是权限子系统的包私有类，不出现在任何签名文件中。

**`Permission.kt`** —  
`frameworks/base/services/permission/java/com/android/server/permission/access/permission/Permission.kt`，185 行。一个 `data class`，建模单个权限条目，并带有一个常量的 `companion object`：

```kotlin
data class Permission(
    val permissionInfo: PermissionInfo,
    val isReconciled: Boolean,
    val type: Int,
    val appId: Int,
    @Suppress("ArrayInDataClass") val gids: IntArray = EmptyArray.INT,
    val areGidsPerUser: Boolean = false
) {
    ...
    companion object {
        const val TYPE_MANIFEST = 0
        const val TYPE_DYNAMIC = 2

        fun typeToString(type: Int): String = ...
    }
}
```

该文件展示了哪些特性会成为公共 API 的负担——`data class` 合成 `equals`、`hashCode`、`toString`、`copy`、`componentN`；默认参数值；伴生对象常量——所有这些在此处都无后果，因为 `services/permission/` 之外没有任何东西按类型引用 `Permission`。

**权限子系统测试**。`services/tests/` 中的 Kotlin 文件完善了整体情况。JUnit 的运行器是 Java；当 Kotlin 测试需要 `@BeforeClass` 设置时，Java 运行器需要在测试类上有一个静态方法。因此 Kotlin 测试代码将设置放在 `companion object` 内，并用 `@JvmStatic` 注解。`services/tests/displayservicetests/` 中的测试工具文件使用 `@JvmOverloads` 向尚未迁移到 Kotlin 的 Java 测试代码暴露带有默认参数的辅助方法。这些用法不会出现在生产环境中，因为 AOSP 中的生产环境 Kotlin 只调用 Java；只有 Java 测试运行器才实际需要从外部访问 Kotlin。

关于 Kotlin 出现位置的几个补充说明有助于完善整体画面：

**CTS Kotlin 测试**。大约 925 个 Kotlin 文件位于 `cts/` 下。CTS 验证 OEM 构建是否符合 Android 兼容性定义；CTS 中的测试必然能从测试运行器以 Java 方式调用，但测试主体本身可以是 Kotlin。CTS 可以自由使用 Kotlin，因为这些测试并不随系统一起发布——它们对系统运行。冻结永久的约束不适用。

**Settings、Launcher3 和应用层**。这些应用随系统映像发布，但从功能上讲是应用。它们针对公共 SDK 编译，并共享与第三方应用相同的生命周期约束；它们对 Kotlin 的使用受任何良好管理的 Kotlin 代码库相同规则的约束。Settings 与框架之间的 ABI 是公共 + 系统 API 表面——Java 类型——尽管 Settings 的内部类大量使用 Kotlin。

**SystemUI 的角色**。SystemUI 是与 system_server 相邻的进程，承载锁屏、通知、快捷设置和系统栏。它是 AOSP 中最大的 Kotlin 代码库，包含 7,846 个文件。SystemUI 与平台其他部分的接口通过明确定义的边界：用于 binder 调用的 AIDL、用于共享状态的 Content Provider、用于启动活动的 Intent。这些边界均不暴露 Kotlin 类型作为参数。SystemUI 可以自由重构；它向系统其余部分呈现的 ABI 受 AIDL 和平台 Intent 契约的约束。

**`frameworks/base/services/` 中的测试**。在 `@JvmOverloads`、`@JvmStatic` 和「权限子系统测试」下提到的 Kotlin 测试/Java 运行器互操作模式同样出现在 `services/tests/` 中；请参考那些小节。

**`frameworks/base/core/` 中的 Kotlin**。这里的 35 个文件是一个有趣的离群值。它们包含一些支持工具、偶尔的辅助类以及少量较新的代码。没有一个出现在 `current.txt` 的公共 API 条目中，因为 Kotlin 源码中没有声明任何跨越到 `android.*` 命名空间并通过 metalava 解析为公共成员的 `public` 类型。Kotlin 源码可以放在 `frameworks/base/core/` 中，只要它不进入公共 API 表面——而 API 检查正是强制这一边界的机制。

**kotlin-stdlib 引导包含**。当 Soong 计算引导类路径时，会添加 stdlib jar，以便引导映像中的 Kotlin 类在运行时解析其 stdlib 依赖。这意味着像 `kotlin.collections.MapsKt`、`kotlin.coroutines.Continuation`、`kotlin.Result` 和 `kotlin.Metadata` 这样的 stdlib 类型可以从系统中的任何进程访问。它们不会出现在 `current.txt` 中，因为 metalava 被配置为排除它们，但它们在运行时存在。未来的 Kotlin 公共表面方案需要决定 stdlib 类型是否应成为公共 API 的一部分（如果是，任何返回 stdlib 类型的公共方法都会传递性地将其纳入），还是公共 API 只能使用经过审查的 stdlib 子集。
## 最难以公开面世的 Kotlin 特性

「ABI 鸿沟」一节逐一介绍了具体的生成机制。本节则退后一步，将这些特性依照它们在冻结的公开表面上施加的设计压力种类进行分组。

**伴生对象（Companion objects）。** 正如「Java/Kotlin ABI 鸿沟」中 `@JvmStatic` 小节所详述的，每个伴生对象都锁定了一个选择：是否在外部类上暴露静态成员。这个选择在 `current.txt` 中是可观察的；一旦做出，便无法撤销。对于内部代码，默认行为——Java 调用者通过 `Foo.Companion` 访问——是可以接受的，因为不存在 Java 调用者。但对于公开类，这个选择是永久性的，并影响每位应用开发者的 IDE 体验。还有一个下游的微妙之处：标记了 `@JvmStatic` 的伴生对象成员在字节码中会被复制，一份在伴生类上，一份在外部类上。任何对该成员的反射查找都会看到两个副本，而遍历类层次结构的工具（如 Hilt 风格的依赖注入、模拟生成器、运行时注解扫描器）必须处理这种重复。

**默认参数（Default arguments）。** 详见 `@JvmOverloads` 小节。一个永久冻结的后果是：在公开 Kotlin 函数中重新排列参数会静默地破坏先前合成的重载；而事后添加 `@JvmOverloads`（或移除它）则会改变重载集合的大小。还有一个与演进相关的问题：即使在 Kotlin 内部，在现有函数的*末尾*添加一个带默认值的新参数是源码兼容的，但并不总是二进制兼容的，因为合成的 `$default` 辅助函数使用一个位掩码，其宽度依赖于参数个数。当一个函数跨越 kotlinc 内部的宽度阈值时，会得到不同的 `$default` 合成形态，需要重新编译所有调用者。Java 没有等效机制；要么添加一个新重载，要么不做。

**内联类 / 值类（Inline classes / value classes）。** 详见值类小节。名称修饰（mangling）方案依赖于 kotlinc；每个接收或返回值类的方法所推断出的 JVM 签名是一个哈希值，而不是稳定的字符串。对于公开 API，整个名称修饰规范需要被声明为一种二进制契约，使得 kotlinc 不能随意演进。还有一个二阶问题：值类在某些调用边界会“拆箱”，在另一些边界会“装箱”。确切的拆箱规则——`UserId` 何时作为 `long` 传递，何时作为对象引用传递——也是 kotlinc 的生成决策，会影响 Java 调用者可见的 JVM 签名。

**类型别名（Typealiases）。** Kotlin 的类型别名仅在源码层面有效。`typealias UserId = Long` 在 JVM 层面解析为 `Long`——对签名没有影响。在内部 Kotlin 中它们完全安全，在公开边界上也是安全的，*前提是* metalava 在生成 `current.txt` 之前能够展开它们。如今 metalava 对它所消费的 Kotlin 源码已经这样做了。风险纯粹在于工具层面。另一方面，类型别名不会将其自身标识带入 API：两个解析为相同底层类型的类型别名在 JVM 层面是无法区分的，因此 `current.txt` 只能显示已解析的类型，而不能显示源码作者使用的别名。对于将命名视为契约一部分的公开 API，这是一个源码层面的便利，必须在 API 边界处被摊平。

**`suspend` 函数（`suspend` functions）。** 详见 suspend 小节。`Continuation` 参数和 `Object` 擦除返回类型编码了 kotlinc 对协程降级（coroutine lowering）的选择。对于冻结的公开 API，这种降级需要成为一项契约。降级还会将公开 API 与协程运行时纠缠在一起：`Continuation` 接口位于 `kotlin.coroutines` 中，但实际的协程机制（调度器、上下文、取消、结构化并发）位于 `kotlinx.coroutines` 中——这是一个独立的库，拥有自己的版本节奏，且不属于启动类路径（boot classpath）。公开的 `suspend` API 必须声明哪个协程运行时是隐式契约，或者必须自带运行时，或者必须保持不可知——这些都是非平凡的决策。

**空值注解（Nullability annotations）。** Kotlin 的 `T?` 与 `T` 在 JVM 方法签名中通过 `@Nullable`/`@NonNull` 注解（通常是 JetBrains 注解 `org.jetbrains.annotations.Nullable` 和 `.NotNull`）体现。对于 Java 调用者，这些注解是建议性的——字节码签名不论有无注解都是相同的。对于消费 Java API 的 Kotlin 调用者，注解则很重要：它们决定了 Kotlin 推断出 `T` 还是 `T?`。公开框架的 Java 使用 `androidx.annotation.Nullable`/`androidx.annotation.NonNull` 来表达相同意图。迁移到 Kotlin 源码要么显式保留这些注解，要么依赖 kotlinc 生成 JetBrains 风格的注解——而框架的空值处理策略必须声明哪个注解命名空间是契约。还有一个更隐蔽的问题涉及“平台类型”（platform types）：当 Kotlin 代码消费没有空值注解的 Java API 时，参数或返回类型会变成“平台类型”，不进行编译时空值检查。反过来——C++ 面：一个 Kotlin 公开 API 被 Java 消费——空值信息会完全丢失，除非 metalava 被教导将其投影到 Java 可调用的注解中。

**密封类和密封接口（Sealed classes and sealed interfaces）。** Kotlin 的 `sealed` 类将子类化限制为在同一文件或模块中声明的一组已知类型。字节码通过 `kotlin.Metadata` 标志标记该类，Kotlin 的穷尽 `when` 检查依赖于该标志。从 Java 角度看，密封性在语言层面是不可见的：如果 JVM 不强制执行源码级别的子类化限制，Java 调用者可以扩展密封类。kotlinc 仅在定位到 JVM 17+ 时才会生成 JVM `PermittedSubclasses` 属性，因此公开 Kotlin 密封类的强制力底线取决于 kotlinc 的目标版本——这本身就是一个冻结轴。一个公开的 Kotlin 密封类必须承诺一种能够在 SDK 生命周期内同时经受 Kotlin 和 Java 消费者考验的密封语义。

**扩展函数（Extension functions）。** Kotlin 扩展函数——`fun String.lastSegment(): String`——编译为一个静态方法，其第一个参数是接收者。包含该静态方法的类以源文件命名（默认情况下为 `UtilsKt`）。对于 Java 调用者，扩展函数只是一个合成类上的静态方法；对于 Kotlin 调用者，则可以通过接收者的点号表示法访问。向框架添加一个公开扩展函数会在一个新的（或现有的）Kt 类上添加一个静态方法，移除它则会删除该方法。扩展函数位于哪个文件、接收者是第一个还是最后一个参数，所有这些选择在 `current.txt` 中都是可观察的。

在每种情况下，该特性在内部都很便利，但在外部却受到约束。反复出现的主题与 ABI 部分描述的相同：Kotlin 的源码层抽象比 Java 更丰富，而这种丰富性的代价是在编译时支付的——将单个声明映射为一*组* JVM 产物，其确切组成取决于编译器。一个永久冻结的表面需要每个产物都是可单独命名的、可单独引用的，并且在每一次未来的编译器升级中都能被单独保留。
## 采用所需的准备工作

以下是一组约束的快照，而非路线图。如果 AOSP 项目决定接纳 Kotlin 进入公开框架 API 表面，那么以下列表列出了需要满足的条件。各项按依赖顺序排列：后续每一项均以前几项为前提。

1. **稳定的 Kotlin 元数据格式，声明为二进制契约。** 嵌入在每个 Kotlin 类文件中的 `kotlin.Metadata` 注解编码了源码级别的形态（密封层级、可空性、默认值、挂起降级），这些被 Kotlin 反射和工具链使用。目前该格式有版本控制且与 kotlinc 耦合。Kotlin 社区已通过 KEEP（Kotlin 演进与增强流程）提案讨论了二进制稳定性问题。为了使 AOSP 在公开表面使用 Kotlin，元数据格式必须是一个声明式的、外部版本化的二进制契约，具有明确的向后和向前兼容性保证，以及匹配 AOSP 十年周期的弃用策略。当前每个 `kotlin.Metadata` 版本的兼容性行为是“kotlinc N 可以读取 kotlinc N-K（对于某个有限 K）生成的元数据”——这个 K 对于频繁重新编译的 Gradle 驱动的 Kotlin 项目来说足够，但不足以应对十年周期。

2. **支持 Kotlin 的 metalava，能输出 `current.txt` 等效签名。** `tools/metalava/FORMAT.md` 中定义的签名格式需要增加对 Kotlin 结构的语法：`suspend`、`inline`、`value class`、`data class`、`sealed class`/`interface`、默认参数、可空性、`companion object` 形态。每一项添加本身都是一个 API 设计问题——新语法必须能在文本模型中往返，并能经受未来 kotlinc 的演进。`tools/metalava/metalava-model-text/` 中的文本模型需要扩展以解析和输出新结构，而 `tools/metalava/metalava/src/main/.../ComparisonVisitor.kt` 中的比较逻辑需要为哪些 Kotlin 特定的变更构成破坏性差异制定规则。目前 metalava 可以通过其 PSI 模型（`tools/metalava/metalava-model-psi/`）读取 Kotlin 源码，但输出的是 Java 投影签名。

3. **追踪 Kotlin 描述符的隐藏 API 强制机制。** `out/soong/hiddenapi/hiddenapi-flags.csv` 中的 CSV 使用原始的 JVM 描述符。Kotlin 类已经通过 kotlinc 输出的形态出现在其中，但每个源码特性的多重性（一个 `@JvmOverloads` 声明产生 N 个描述符行）使得基于源码的策略难以表达。描述符级别的 CSV 需要一个更高级的伴随映射，将“源码声明 X 在公开 API 中”映射到“JVM 描述符 {d1, d2, ..., dN} 必须全部一致地标记”。没有这个映射，更新 Kotlin 公开 API 的作者就无法轻松确认所有生成的描述符都落入了正确的隐藏 API 类别。

4. **更新后的文档工具链。** Dackka 当前能够理解 Kotlin 源码，但参考文档需要一个共享模型，其中 Kotlin 源码级视图和 Java JVM 投影视图都是第一等公民。使用 Java 工具链针对 Kotlin 平台 API 的应用开发者必须看到一致的 Javadoc；使用 Kotlin 工具链的应用开发者必须看到源码级别的 Kotlin 签名。当前模型假设底层 API 是 Java 形态的。一个真正的双语 API 表面意味着双语文档，且工具链需要理解：例如，Kotlin `data class` 在 Kotlin 视角下应以其源码字段渲染，而在 Java 视角下则应以合成的 `componentN` 方法渲染。

5. **API 委员会对命名约定规则做出裁决。** `tools/metalava/API-LINT.md` 中的 lint 规则针对 Java 命名约定校准（`is`/`get` 访问器对、复数集合方法、`setOnXxxListener` 回调注册模式）。Kotlin 惯用语言——属性语法、运算符重载、中缀函数、扩展函数——需要明确的接受或拒绝规则，并由 API 委员会作为政策批准。这些规则还必须与 Java 可调用投影组合：公开类上的 Kotlin `var` 编译成 `getX`/`setX` Java 访问器，但规则正文需要指定 Kotlin 源码是否使用 `var`、Java 访问器名称，还是两者都作为规范的契约。

6. **kotlinc 发布与 AOSP 节奏对齐。** 框架能够采用而不在任何公开类上产生可观察签名变化的 kotlinc 版本。这是最强的约束，因为它将两个独立组织的发布周期捆绑在一起。AOSP 大约每年发布一次主要 SDK；kotlinc 的发布火车更快且不与 SDK 边界对齐。实际的缓解措施是声明“每个公开 API 表面冻结一个 kotlinc 版本”——相当于 Kotlin 的 `LOCAL_SDK_VERSION`——使得每个已发布的 SDK 绑定到产生其签名的那个 kotlinc。实施该措施需要 Soong 机制追踪哪个 kotlinc 编译了哪个 `current.txt`，并对下游 Mainline 模块强制绑定。

7. **迁移和审计工具链。** 即使上述所有条件都满足，AOSP 项目仍将面临一次性迁移成本。每个提议进行 Kotlin 化的现有 Java 公开 API 类都需要并排审计：确认将这些源码声明通过新的支持 Kotlin 的 metalava 处理时，能产生与 Java 源码相同的 `current.txt` 条目。任何条目差异都是二进制破坏。目前尚不存在这样的审计工具。

8. **对 `suspend` API 的协程运行时决策。** 正如“对公开表面最困难的 Kotlin 特性”中所讨论的，公开的 `suspend` API 将消费者与协程运行时绑定在一起。AOSP 必须（a）将 `kotlinx.coroutines` 声明为冻结的平台库，并承担由此带来的所有二进制稳定性义务，或者（b）提供自己的最小协程运行时，或者（c）完全避免在公开表面使用 `suspend`。每个选项都是多年期的承诺。

此列表是当前从 AOSP 代码树内部可见的约束快照。它不预测这些约束将如何（或是否）被解决，也不倡导着手处理其中任何一项。
## 试用（Try It）

下面的五个练习可以让你在真实的 AOSP 检出环境中验证附录中的说法。每个练习使用的命令均从 AOSP 根目录执行。

### 练习 C-1：盘点平台树中的 Kotlin 文件

附录顶部的非对称表是通过统计选定路径下的 `.kt` 文件生成的。执行相同的 `find` 命令来确认你本地树中的数字，然后与附录中的清单表进行对比。

```bash
cd $AOSP

echo "frameworks/base/services Kotlin: $(find frameworks/base/services -name '*.kt' | wc -l)"
echo "frameworks/base/core Kotlin:     $(find frameworks/base/core -name '*.kt' | wc -l)"
echo "packages/SystemUI Kotlin:        $(find frameworks/base/packages/SystemUI -name '*.kt' | wc -l)"
echo "packages/apps/Settings Kotlin:   $(find packages/apps/Settings -name '*.kt' | wc -l)"
echo "packages/apps/Launcher3 Kotlin:  $(find packages/apps/Launcher3 -name '*.kt' | wc -l)"
echo "cts Kotlin:                      $(find cts -name '*.kt' | wc -l)"
echo "frameworks/base total Kotlin:    $(find frameworks/base -name '*.kt' | wc -l)"
echo "frameworks/base total Java:      $(find frameworks/base -name '*.java' | wc -l)"
```

**预期输出**：数字的数量级应与表中一致，其中 `frameworks/base/core` 和 `frameworks/base/services` 相对于 Java 总数都较小。确切的计数会随着代码树的发展而变化。

### 练习 C-2：检查公共 API 签名文件

打开 `frameworks/base/core/api/current.txt` 并查看其结构。该文件很大（约 6.5 万行），因此请使用分页器。

```bash
cd $AOSP

# Header
head -5 frameworks/base/core/api/current.txt

# Find a class entry
grep -n 'public final class Manifest ' frameworks/base/core/api/current.txt

# Locate the Java source for that class
find frameworks/base/core -name 'Manifest.java' -path '*/java/android/*'

# Confirm the file is Java
head -3 frameworks/base/core/java/android/Manifest.java
```

**要查看的内容**：签名文件以 `// Signature format: 6.0` 开头，接着是 `package android {`。每个类都用 Java 风格语法描述。`Manifest.java` 源文件应存在于 `frameworks/base/core/java/android/Manifest.java`，并且是 Java 文件，而非 Kotlin。

### 练习 C-3：追踪一个通过 Binder 实现的 Kotlin 服务

`AccessCheckingService` 是平台中少数生产级 Kotlin 服务之一。确认尽管其源码是 Kotlin，但它暴露给其他系统代码的契约却是 Java 形态的。

```bash
cd $AOSP

# The Kotlin source
ls -l frameworks/base/services/permission/java/com/android/server/permission/access/AccessCheckingService.kt

# Confirm it extends SystemService
grep -n 'class AccessCheckingService' \
    frameworks/base/services/permission/java/com/android/server/permission/access/AccessCheckingService.kt

# The Java interfaces it registers with LocalServices
grep -rn 'PermissionManagerServiceInterface\|AppOpsCheckingServiceInterface' \
    frameworks/base/services/permission/java/com/android/server/permission/access/AccessCheckingService.kt

# Find the AIDL definition for the binder surface
find frameworks/base -name 'IPermissionManager.aidl'
```

**要查看的内容**：`AccessCheckingService` 继承自 Java 的 `SystemService` 基类，注册了 Java 接口，相应的 Binder 表面定义在 `.aidl` 文件中，该文件编译为 Java 桩代码。Kotlin 实现永远不会以 Kotlin 的形式跨越进程边界。

### 练习 C-4：在 AOSP 中查找 `@JvmStatic` / `@JvmOverloads`

这两个注解用于使 Kotlin 代码可从 Java 中调用。生产框架代码很少需要它们，因为生产级 Kotlin 会调用 Java（而非相反）。通过在代码树中搜索来验证这一模式。

```bash
cd $AOSP

# Where does @JvmStatic appear in services?
grep -rln '@JvmStatic' frameworks/base/services/ | head -10

# Where does @JvmOverloads appear in services?
grep -rln '@JvmOverloads' frameworks/base/services/ | head -10

# Same searches scoped to production (non-test) code only
grep -rln '@JvmStatic' frameworks/base/services/ | grep -v '/tests/' | head -10
grep -rln '@JvmOverloads' frameworks/base/services/ | grep -v '/tests/' | head -10
```

**要查看的内容**：前两次搜索的每个命中结果都在 `tests/` 子目录中。第三次和第四次搜索没有返回结果。关键结论：AOSP 服务中的 Kotlin 是单向的（Kotlin 调用 Java）；它不需要将自己投射回 Java 可调用的形态，这就是 `@JvmStatic` 和 `@JvmOverloads` 在生产代码中缺席的原因。公共 API 则到处都需要这些注解，并且必须永远承诺它们的发出形态。

### 练习 C-5：检查 metalava

Metalava 是定义公共 API 契约的工具。阅读其顶层布局、格式规范以及兼容性文档。

```bash
cd $AOSP

# Top-level layout
ls tools/metalava/

# Main readme
head -40 tools/metalava/README.md

# Format spec for current.txt
wc -l tools/metalava/FORMAT.md
head -40 tools/metalava/FORMAT.md

# Compatibility policy
head -40 tools/metalava/COMPATIBILITY.md

# API lint rules
head -40 tools/metalava/API-LINT.md

# Module count
ls -d tools/metalava/metalava-* | wc -l

# Total Kotlin source size of the tool itself
find tools/metalava -name '*.kt' | wc -l
```

**要查看的内容**：该工具本身是 Kotlin 编写的（`.kt` 文件数量大约为 657），但它输出的签名格式（`FORMAT.md`）不包含 Kotlin 特有的语法。兼容性策略决定了是否允许对 `current.txt` 进行修改；它没有单独的 Kotlin 轨道。模块列表（`metalava-*` 目录）显示了语言前端和文本模型。运行 metalava 工具需要构建好的二进制文件，不属于本练习范围。
## 概述

Kotlin 在 AOSP 内部的作用与其在公开 API 表面上的缺席之间的不对称并非风格偏好所致。这是四个约束共同作用于同一产物——位于 `prebuilts/sdk/<N>/public/api/android.txt` 的按 SDK 冻结的签名快照及其实时源 `frameworks/base/core/api/current.txt`——所造成的结果。

第一个约束是契约的生命周期。服役中的设备在近十年内停留在固定的 SDK 级别上。`current.txt` 中的每个签名必须在整个生命周期内兼容每个 kotlinc 版本、每个 Kotlin 元数据格式修订版、每个标准库变更。这一生命周期约束不适用于内部 Kotlin，因为编译器发出的签名中的任何变化都会在下次构建中通过重新编译被吸收。

第二个约束是二进制映射。Java 源声明一对一地映射到 JVM 签名。Kotlin 源声明则映射到一组 JVM 构件——重载、名称修饰、伴生访问器、合成辅助方法、`Continuation` 参数、元数据 blob——其组成取决于编译器。冻结这组构件需要独立冻结每个部分。「Java/Kotlin ABI 差距」一节介绍了这种多样性体现的八个特性类别；每个类别本身都是一个冻结问题。

第三个约束是工具链。Metalava、隐藏 API 执行、Doclava/Dackka、jarjar 以及 `@SystemApi`/`@UnsupportedAppUsage` 注解管道都在 JVM 描述符上运行。它们虽然能消费 Kotlin 源（metalava 和 Dackka 可以读取），但输出的是语言无关的 JVM 形态契约——`current.txt` 文本、描述符 CSV、Javadoc HTML。Kotlin 形态的公开 API 需要能够将 Kotlin 构造作为一等公民的并行工具。工具链本身并不反对 Kotlin；它只是尚未对 Kotlin 源码层进行建模。

第四个约束是运行时共享。框架 jar 被加载到与从 zygote 派生的每个应用进程共享的单个引导类路径中，而父优先的类加载器委托意味着 BOOTCLASSPATH 中的任何类型都会覆盖应用 APK 中同名的类型。将 Kotlin 签名放到公开 API 上会强制将 `kotlin-stdlib` 放入引导类路径，这将覆盖每个应用的 Gradle 构建所打包的任何版本的 `kotlin-stdlib`。OEM 无法在设备镜像内部解决此问题，应用开发者也无法在 APK 内部解决；唯一的出路是 WebView 风格的按进程 zygote 隔离，而 AOSP 目前仅在一种充分合理的场景下为此付出代价。

结果如清单所示。Kotlin 存在于应用和 UI 层、测试代码、metalava 自身、权限子系统以及 `frameworks/base/core/` 的少数角落中。它没有出现在 `current.txt` 中，因为将其放入其中的成本尚未完全承担。
## 关键源文件参考

| 路径 | 用途 |
|------|------|
| `tools/metalava/` | 签名工具（signature tool），本身为 Kotlin（657 个 .kt 文件），生成语言无关的签名文本。 |
| `tools/metalava/FORMAT.md` | `current.txt` 文本格式规范（specification）。 |
| `tools/metalava/COMPATIBILITY.md` | metalava 对签名漂移（signature drift）执行的兼容性策略（compatibility policy）。 |
| `tools/metalava/API-LINT.md` | API lint 规则文档。 |
| `frameworks/base/core/api/current.txt` | 公共 API 签名快照（public API signature snapshot）（`android.*`）；约 65000 行。 |
| `frameworks/base/services/api/current.txt` | 系统服务 API 表面（API surface）。 |
| `frameworks/base/api/` | 协调签名生成的构建逻辑（build logic）（`api.go`、`Android.bp`、`StubLibraries.bp`、`ApiDocs.bp`）。 |
| `prebuilts/sdk/<N>/public/api/android.txt` | SDK 级别 N 的冻结公共 API 签名（frozen public API signature）（例如 `prebuilts/sdk/34/public/api/android.txt`）。 |
| `prebuilts/sdk/<N>/public/android.jar` | 应用在 SDK 级别 N 编译时使用的冻结桩 jar（frozen stub jar）。 |
| `frameworks/base/boot/hiddenapi/hiddenapi-unsupported.txt` | 源阻止列表（source blocklist）：完全阻止的 API。 |
| `frameworks/base/boot/hiddenapi/hiddenapi-unsupported-packages.txt` | 源阻止列表：整个被阻止的软件包。 |
| `frameworks/base/boot/hiddenapi/hiddenapi-max-target-o.txt` | 源阻止列表：旧版 O 及更早 API。 |
| `frameworks/base/boot/hiddenapi/hiddenapi-max-target-p.txt` | 源阻止列表：P 及更早 API。 |
| `frameworks/base/boot/hiddenapi/hiddenapi-max-target-q.txt` | 源阻止列表：Q 及更早 API。 |
| `frameworks/base/boot/hiddenapi/hiddenapi-max-target-r-loprio.txt` | 源阻止列表：R 及更早 API（低优先级）。 |
| `out/soong/hiddenapi/hiddenapi-flags.csv` | 生成的描述符强制执行表（generated descriptor enforcement table）（约 75 万行）。 |
| `prebuilts/runtime/appcompat/hiddenapi-flags.csv` | 为应用兼容性检查提供的预构建描述符表（prebuilt descriptor table）（约 51 MB）。 |
| `build/soong/java/kotlin.go` | Soong kotlinc Ninja 规则（编译、快照、增量）。 |
| `build/soong/java/kotlin_test.go` | kotlinc 规则的单元测试（unit tests）。 |
| `build/soong/java/config/kotlin.go` | Soong 配置：kotlinc 二进制路径、插件、禁止的标志。 |
| `external/kotlinc/` | 固定的预构建 kotlinc。 |
| `external/kotlinc/build.txt` | 固定的 kotlinc 版本戳（`2.2.0-release-294`）。 |
| `external/kotlinc/bin/kotlinc` | kotlinc 二进制文件。 |
| `external/kotlinc/lib/kotlin-stdlib.jar` | Kotlin 标准库预构建；目前为非引导依赖（没有引导类路径 jar 链接它）。 |
| `external/kotlinc/Android.bp` | `kotlin-stdlib` `java_import` 声明（第 59 行）。 |
| `build/make/target/product/default_art_config.mk` | `PRODUCT_BOOT_JARS` 默认组成（第 38 行）。 |
| `frameworks/base/core/java/com/android/internal/os/ZygoteInit.java` | `preloadClasses()` 读取 `/system/etc/preloaded-classes`（第 284 行）。 |
| `libcore/dalvik/src/main/java/dalvik/system/PathClassLoader.java` | 应用类加载器（app classloader）；父类为引导类加载器（boot classloader）（第 44 行）。 |
| `libcore/ojluni/src/main/java/java/lang/ClassLoader.java` | `loadClass()` 的父优先委托（parent-first delegation）（第 622 行）。 |
| `frameworks/base/core/java/android/webkit/WebViewZygote.java` | 独立的 zygote，将 WebView 的类加载器与主类加载器隔离（第 32 行）。 |
| `external/kotlinc/lib/kotlin-compiler.jar` | Kotlin 编译器 jar。 |
| `external/kotlinc/lib/compose-compiler-plugin.jar` | Compose 编译器插件。 |
| `external/kotlinc/lib/kotlin-annotation-processing.jar` | kapt（Kotlin 注解处理）。 |
| `external/kotlinc/lib/jvm-abi-gen.jar` | JVM ABI 生成插件。 |
| `frameworks/base/services/permission/java/com/android/server/permission/access/AccessCheckingService.kt` | 示例生产 Kotlin 服务（323 行）；继承 `SystemService`。 |
| `frameworks/base/services/permission/java/com/android/server/permission/access/AccessPolicy.kt` | 示例策略层次结构（527 行）；抽象 `SchemePolicy` 及具体子类。 |
| `frameworks/base/services/permission/java/com/android/server/permission/access/permission/Permission.kt` | 示例 `data class`（带伴生对象）（185 行）。 |
| `frameworks/base/services/permission/java/com/android/server/permission/access/AccessPersistence.kt` | 生产环境 `companion object` 使用示例。 |
| `system/apex/docs/README.md` | APEX/Mainline 二进制稳定性文档。 |
| `system/apex/tests/README.md` | APEX 测试基础设施文档。 |
| `system/apex/shim/README.md` | APEX shim 模块文档。 |
| `build/soong/apex/apex.go` | 主 Soong APEX 模块定义。 |
| `build/soong/android/apex.go` | 横切 APEX 工具。 |