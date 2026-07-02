# 第25章：视图系统与输入分发

Android 的**视图系统（View System）**是一个客户端渲染和事件处理框架，它将声明式 XML（或程序化构建）转化为屏幕上的交互像素。它驻留在应用进程中——与第 23 章讨论的服务器端 WindowManagerService 相对——并通过桥接对象 `ViewRootImpl` 与服务器通信。

每一次按钮按压、滚动手势、键盘导航事件以及可访问性查询都流经视图层次结构。每个动画帧都由 `Choreographer` 编排，通过 `ViewRootImpl` 的 `performTraversals()` 汇聚，最终由 HWUI 在专用渲染线程上栅格化。

本章提供了对视图系统详尽且基于源代码的讲解。我们将追踪从 XML 解析到硬件加速渲染的完整生命周期，精确详尽地剖析触摸分发算法，并检视焦点、可访问性、窗口插页（window insets）和自定义视图背后的机制。

---
## 25.1 视图层次：View、ViewGroup、ViewRootImpl

### 25.1.1 基本类

Android 视图（View）系统构建于三大支柱之上：

1. **`View`** —— 原子构建块。屏幕上每个可见元素（Button、TextView、ImageView、自定义控件）都是 `View` 的子类。`View.java` 超过 35,000 行，是 Android 框架中最大的文件之一，负责处理测量、布局、绘制、触摸事件、焦点、无障碍、动画等。

2. **`ViewGroup`** —— 复合容器。`ViewGroup extends View` 并可以持有一个有序的子 `View` 对象列表。诸如 `LinearLayout`、`FrameLayout`、`ConstraintLayout` 和 `RecyclerView` 等布局都是 `ViewGroup` 的子类。

3. **`ViewRootImpl`** —— 桥梁。每个窗口的视图层次顶层都有一个 `ViewRootImpl` 实例，它将应用的视图树连接到 `system_server` 中的 `WindowManagerService`。它拥有 `Surface`、管理 `Choreographer` 回调，并通过 `performTraversals()` 驱动整个测量-布局-绘制循环。

```
Source: frameworks/base/core/java/android/view/ViewGroup.java (line 142)

    public abstract class ViewGroup extends View implements ViewParent, ViewManager {
        ...
        private View mFocused;
        private View mDefaultFocus;
        View mFocusedInCluster;
        ...
    }
```

### 25.1.2 类层次结构

```mermaid
classDiagram
    class View {
        -int mPrivateFlags
        -RenderNode mRenderNode
        -int mMeasuredWidth
        -int mMeasuredHeight
        -int mLeft, mTop, mRight, mBottom
        -ViewParent mParent
        -AttachInfo mAttachInfo
        +measure(int, int)
        +layout(int, int, int, int)
        +draw(Canvas)
        +onMeasure(int, int)
        +onLayout(boolean, int, int, int, int)
        +onDraw(Canvas)
        +dispatchTouchEvent(MotionEvent) boolean
        +onTouchEvent(MotionEvent) boolean
        +invalidate()
        +requestLayout()
    }

    class ViewGroup {
        -View[] mChildren
        -int mChildrenCount
        -TouchTarget mFirstTouchTarget
        +dispatchTouchEvent(MotionEvent) boolean
        +onInterceptTouchEvent(MotionEvent) boolean
        +addView(View)
        +removeView(View)
        +onLayout(boolean, int, int, int, int)*
        +measureChild(View, int, int)
    }

    class ViewRootImpl {
        -View mView
        -Choreographer mChoreographer
        -Surface mSurface
        -ThreadedRenderer mThreadedRenderer
        +setView(View, LayoutParams)
        +scheduleTraversals()
        +performTraversals()
        -performMeasure(int, int)
        -performLayout(LayoutParams, int, int)
        -draw(boolean)
    }

    View <|-- ViewGroup
    ViewGroup <|-- LinearLayout
    ViewGroup <|-- FrameLayout
    ViewGroup <|-- RelativeLayout
    ViewGroup <|-- ConstraintLayout
    ViewRootImpl --> View : mView (root)
    ViewRootImpl --> Choreographer : mChoreographer
    ViewRootImpl --> Surface : mSurface
```

### 25.1.3 窗口与视图的关系

Android 中每个窗口对应一个 `ViewRootImpl` 实例。当调用 `WindowManagerImpl.addView()` 时（例如，当 Activity 的 `DecorView` 首次显示时），将执行以下链式调用：

```
WindowManagerImpl.addView(decorView, layoutParams)
  -> WindowManagerGlobal.addView()
       -> new ViewRootImpl(context, display)
       -> viewRootImpl.setView(decorView, layoutParams, panelParent)
```

在 `ViewRootImpl.setView()` 内部（第 1649 行）：

```
Source: frameworks/base/core/java/android/view/ViewRootImpl.java

    public void setView(View view, WindowManager.LayoutParams attrs,
            View panelParentView, int userId) {
        checkThreadCompat();
        synchronized (this) {
            if (mView == null) {
                mView = view;
                ...
                // Schedule the first layout -before- adding to the window
                // manager, to make sure we do the relayout before receiving
                // any other events from the system.
                requestLayout();
                InputChannel inputChannel = null;
                if ((mWindowAttributes.inputFeatures
                        & WindowManager.LayoutParams.INPUT_FEATURE_NO_INPUT_CHANNEL) == 0) {
                    inputChannel = new InputChannel();
                }
                ...
```

从这段代码中得出的关键点：

- `ViewRootImpl` 将根视图存储在 `mView` 中。
- `requestLayout()` 在窗口添加到服务器*之前*被调用，因此第一次测量/布局过程会在任何输入事件到达之前完成。
- 创建一个 `InputChannel` 来接收从系统服务器中运行的 `InputDispatcher` 发送的输入事件。

### 25.1.4 AttachInfo 结构

当 `View` 附加到窗口时，它会收到一个 `AttachInfo` 对象，该对象包含树中每个视图共享的每窗口状态：

```mermaid
graph TB
    subgraph AttachInfo
        Handler["mHandler (UI thread)"]
        Root["mRootView"]
        TreeObs["mTreeObserver"]
        TR["mThreadedRenderer"]
        WinVis["mWindowVisibility"]
        DrawTime["mDrawingTime"]
        ScrollContainers["mScrollContainers"]
    end
    ViewRootImpl -->|creates| AttachInfo
    View -->|receives via dispatchAttachedToWindow| AttachInfo
```

层次结构中的每个视图都持有对这一个 `AttachInfo` 的引用，从而可以访问用于发布消息的处理程序、用于硬件加速的渲染器、窗口可见性状态以及用于布局更改回调的树观察者。

### 25.1.5 视图标识与视图树

每个视图都有一个数字 ID（通过 XML 中的 `android:id` 或代码中的 `setId()` 设置）和一个可选的临时名称。`findViewById()` 方法对视图树执行深度优先搜索以按 ID 定位视图：

```mermaid
graph TD
    DecorView["DecorView (ViewGroup)"]
    ContentFrame["content (FrameLayout)"]
    LinearLayout["LinearLayout"]
    TextView["TextView id=title"]
    Button["Button id=submit"]
    ImageView["ImageView id=icon"]

    DecorView --> ContentFrame
    ContentFrame --> LinearLayout
    LinearLayout --> TextView
    LinearLayout --> Button
    LinearLayout --> ImageView
```

树在每个 `ViewGroup` 内存储为数组：

```
Source: frameworks/base/core/java/android/view/ViewGroup.java

    private View[] mChildren;
    private int mChildrenCount;
```

子视图按数组顺序绘制（索引 0 先绘制，位于后面子视图之后），不过 `getChildDrawingOrder()` 可以自定义此顺序。

### 25.1.6 私有标志：内部状态机

`View` 通过存储在 `mPrivateFlags`、`mPrivateFlags2`、`mPrivateFlags3` 和 `mPrivateFlags4` 中的一组私有标志位掩码来维护其状态。这些标志控制视图生命周期的几乎每个方面：

| 标志 | 字段 | 十六进制 | 含义 |
|------|-------|---------|------|
| `PFLAG_WANTS_FOCUS` | mPrivateFlags | `0x00000001` | 视图在布局期间请求焦点 |
| `PFLAG_FOCUSED` | mPrivateFlags | `0x00000002` | 视图当前拥有焦点 |
| `PFLAG_SELECTED` | mPrivateFlags | `0x00000004` | 视图被选中 |
| `PFLAG_HAS_BOUNDS` | mPrivateFlags | `0x00000010` | 视图已被分配边界 |
| `PFLAG_DRAWN` | mPrivateFlags | `0x00000020` | 视图至少被绘制过一次 |
| `PFLAG_DRAW_ANIMATION` | mPrivateFlags | `0x00000040` | 视图正在动画中 |
| `PFLAG_SKIP_DRAW` | mPrivateFlags | `0x00000080` | 视图没有绘制内容 |
| `PFLAG_REQUEST_TRANSPARENT_REGIONS` | mPrivateFlags | `0x00000200` | 请求透明区域 |
| `PFLAG_DRAWABLE_STATE_DIRTY` | mPrivateFlags | `0x00000400` | 可绘制状态需要刷新 |
| `PFLAG_MEASURED_DIMENSION_SET` | mPrivateFlags | `0x00000800` | 已调用 setMeasuredDimension() |
| `PFLAG_FORCE_LAYOUT` | mPrivateFlags | `0x00001000` | 强制进行下一次测量/布局 |
| `PFLAG_LAYOUT_REQUIRED` | mPrivateFlags | `0x00002000` | 测量后需要布局 |
| `PFLAG_PRESSED` | mPrivateFlags | `0x00004000` | 视图被按压（触摸按下） |
| `PFLAG_DRAWING_CACHE_VALID` | mPrivateFlags | `0x00008000` | 绘制缓存有效 |
| `PFLAG_DIRTY` | mPrivateFlags | `0x00200000` | 视图需要重新绘制 |
| `PFLAG_INVALIDATED` | mPrivateFlags | `0x80000000` | 视图已失效 |
| `PFLAG_PREPRESSED` | mPrivateFlags | `0x02000000` | 预按压状态（触摸延迟） |

这些标志在单帧期间的生命周期：

```mermaid
stateDiagram-v2
    [*] --> Invalidated: invalidate
    Invalidated --> ForceLayout: requestLayout
    ForceLayout --> Measuring: measure called
    Measuring --> MeasuredSet: setMeasuredDimension
    MeasuredSet --> LayoutRequired: PFLAG_LAYOUT_REQUIRED set
    LayoutRequired --> Laying: layout called
    Laying --> LaidOut: PFLAG3_IS_LAID_OUT set
    LaidOut --> Drawing: draw called
    Drawing --> Drawn: PFLAG_DRAWN set
    Drawn --> CacheValid: PFLAG_DRAWING_CACHE_VALID set
    CacheValid --> [*]: Frame complete
```

理解这些标志对于调试至关重要——当视图拒绝绘制时，标志会揭示它在流水线中的具体卡住位置。`View.toString()` 方法输出一个紧凑的表示：

```
// Example output from View.toString() debug mode:
// V.E..... ........ 0,0-1080,1920 #7f080001 android:id/content
// | | flags: V=VISIBLE, E=ENABLED, F=FOCUSED, etc.
```

### 25.1.7 视图坐标系

视图使用多个可能令人混淆的坐标系：

```mermaid
graph TB
    subgraph "Screen Coordinates"
        SC["(screenX, screenY)<br/>getLocationOnScreen()"]
    end

    subgraph "Window Coordinates"
        WC["(windowX, windowY)<br/>getLocationInWindow()"]
    end

    subgraph "Parent Coordinates"
        PC["(mLeft, mTop, mRight, mBottom)<br/>getLeft(), getTop()"]
    end

    subgraph "Local Coordinates"
        LC["(0,0) to (width, height)<br/>getWidth(), getHeight()"]
    end

    subgraph "Scroll-Adjusted"
        SAC["Offset by (mScrollX, mScrollY)<br/>getScrollX(), getScrollY()"]
    end

    SC --> WC
    WC --> PC
    PC --> LC
    LC --> SAC
```

| 坐标系 | 原点 | 用途 |
|---------|------|------|
| 屏幕（Screen） | 物理显示屏的左上角 | `getLocationOnScreen()`，无障碍 |
| 窗口（Window） | 窗口表面的左上角 | `getLocationInWindow()`，触摸事件 |
| 父布局（Parent） | 视图在父布局中的位置 | `mLeft`，`mTop`，`getX()`，`getY()` |
| 局部（Local） | 视图内容区域的左上角 | `onDraw()`，`onTouchEvent()` |
| 滚动（Scroll） | 按滚动位置偏移 | `onDraw()` 中的 Canvas |

`getX()` 和 `getY()` 方法返回包含平移的可视位置：`getX() = mLeft + getTranslationX()`。这对于正在动画的视图很重要——`getLeft()` 返回布局位置，而 `getX()` 返回实际的可视位置。

### 25.1.8 ViewTreeObserver

每个视图层次都有一个 `ViewTreeObserver`，提供全局布局事件的回调：

| 回调 | 触发时机 |
|------|----------|
| `OnGlobalLayoutListener` | 布局过程完成后 |
| `OnPreDrawListener` | 即将绘制前；可以取消绘制 |
| `OnDrawListener` | 每次绘制过程中 |
| `OnScrollChangedListener` | 当任何视图滚动时 |
| `OnGlobalFocusChangeListener` | 当焦点在视图之间移动时 |
| `OnWindowAttachListener` | 当视图树附加/分离窗口时 |
| `OnWindowFocusChangeListener` | 当窗口获得/失去焦点时 |
| `OnTouchModeChangeListener` | 当触摸模式改变时 |

`OnGlobalLayoutListener` 通常用于在视图布局完成后测量它们，因为在布局前 `getWidth()` / `getHeight()` 返回 0：

```java
view.getViewTreeObserver().addOnGlobalLayoutListener(
    new ViewTreeObserver.OnGlobalLayoutListener() {
        @Override
        public void onGlobalLayout() {
            // View has been measured and laid out
            int width = view.getWidth();
            int height = view.getHeight();
            // Remove listener to avoid repeated calls
            view.getViewTreeObserver()
                .removeOnGlobalLayoutListener(this);
        }
    });
```

---
## 25.2 测量-布局-绘制循环

Android 视图系统的核心渲染循环是**测量-布局-绘制**循环，由 `ViewRootImpl.performTraversals()` 驱动。当 UI 需要更新时，该方法在每一帧调用一次，由 `Choreographer` 在下一个 VSYNC 触发。

### 25.2.1 三个阶段

```mermaid
sequenceDiagram
    participant Choreographer
    participant VRI as ViewRootImpl
    participant Root as Root View
    participant Child as Child Views

    Choreographer->>VRI: doTraversal()
    VRI->>VRI: performTraversals()
    Note over VRI: Phase 1: MEASURE
    VRI->>VRI: performMeasure(widthSpec, heightSpec)
    VRI->>Root: measure(widthSpec, heightSpec)
    Root->>Root: onMeasure(widthSpec, heightSpec)
    Root->>Child: child.measure(childWidthSpec, childHeightSpec)
    Child->>Child: onMeasure(childWidthSpec, childHeightSpec)
    Child-->>Root: setMeasuredDimension(w, h)
    Root-->>VRI: setMeasuredDimension(w, h)

    Note over VRI: Phase 2: LAYOUT
    VRI->>VRI: performLayout(lp, desiredW, desiredH)
    VRI->>Root: layout(0, 0, measuredW, measuredH)
    Root->>Root: onLayout(changed, l, t, r, b)
    Root->>Child: child.layout(cl, ct, cr, cb)
    Child->>Child: onLayout(changed, l, t, r, b)

    Note over VRI: Phase 3: DRAW
    VRI->>VRI: draw(fullRedrawNeeded)
    VRI->>Root: updateDisplayListIfDirty()
    Root->>Root: draw(canvas) or dispatchDraw(canvas)
    Root->>Child: child.updateDisplayListIfDirty()
    Child->>Child: draw(canvas)
```

### 25.2.2 MeasureSpec：约束协议

测量系统使用 `MeasureSpec`（一个打包的 32 位整数，将**模式**和**大小**编码在一个 `int` 中）从父视图向子视图传递约束：

```
Source: frameworks/base/core/java/android/view/View.java (line 31989)

    public static class MeasureSpec {
        private static final int MODE_SHIFT = 30;
        private static final int MODE_MASK  = 0x3 << MODE_SHIFT;

        public static final int UNSPECIFIED = 0 << MODE_SHIFT;  // 0x00000000
        public static final int EXACTLY     = 1 << MODE_SHIFT;  // 0x40000000
        public static final int AT_MOST     = 2 << MODE_SHIFT;  // 0x80000000

        public static int makeMeasureSpec(int size, int mode) {
            return (size & ~MODE_MASK) | (mode & MODE_MASK);
        }

        public static int getMode(int measureSpec) {
            return (measureSpec & MODE_MASK);
        }

        public static int getSize(int measureSpec) {
            return (measureSpec & ~MODE_MASK);
        }
    }
```

三种模式及其含义：

| 模式 | 值 | 含义 | 触发条件 |
|------|-------|---------|-------------|
| `EXACTLY` | `0x40000000` | 子视图必须精确为此大小 | `match_parent` 或显式 dp/px |
| `AT_MOST` | `0x80000000` | 子视图可以最大为此大小 | `wrap_content` |
| `UNSPECIFIED` | `0x00000000` | 无约束；子视图自行决定 | ScrollView 测量其子视图 |

高两位存储模式，剩余 30 位存储大小，最大可测量维度为 2^30 - 1 = 1,073,741,823 像素。

```mermaid
graph LR
    subgraph "MeasureSpec (32-bit int)"
        Bits31_30["Bits 31-30: MODE"]
        Bits29_0["Bits 29-0: SIZE"]
    end

    Bits31_30 -->|"00"| UNSPECIFIED
    Bits31_30 -->|"01"| EXACTLY
    Bits31_30 -->|"10"| AT_MOST
```

### 25.2.3 View.measure() —— 入口点

`View.measure()` 被声明为 `final`——子类不能重写它，而是重写 `onMeasure()`。`measure()` 方法处理：

1. **测量缓存**——一个 `LongSparseLongArray`，以宽度和高度 MeasureSpec 的拼接为键。如果之前使用过相同的约束且视图未被强制布局，则直接复用缓存的尺寸，而不调用 `onMeasure()`。
2. **强制布局标志**——`PFLAG_FORCE_LAYOUT` 强制进行新的测量，忽略缓存状态。
3. **光学边界**——针对具有光学插入（例如 9-patch 背景中的阴影）的视图进行的调整。

```
Source: frameworks/base/core/java/android/view/View.java (line 28787)

    public final void measure(int widthMeasureSpec, int heightMeasureSpec) {
        ...
        long key = (long) widthMeasureSpec << 32 |
                   (long) heightMeasureSpec & 0xffffffffL;
        if (mMeasureCache == null) mMeasureCache = new LongSparseLongArray(2);

        final boolean forceLayout =
            (mPrivateFlags & PFLAG_FORCE_LAYOUT) == PFLAG_FORCE_LAYOUT;
        ...
        if (forceLayout || needsLayout) {
            mPrivateFlags &= ~PFLAG_MEASURED_DIMENSION_SET;
            resolveRtlPropertiesIfNeeded();
            int cacheIndex = ...;
            if (cacheIndex < 0) {
                onMeasure(widthMeasureSpec, heightMeasureSpec);
            } else {
                long value = mMeasureCache.valueAt(cacheIndex);
                setMeasuredDimensionRaw((int)(value >> 32), (int)value);
            }
            // Verify setMeasuredDimension() was called
            if ((mPrivateFlags & PFLAG_MEASURED_DIMENSION_SET)
                    != PFLAG_MEASURED_DIMENSION_SET) {
                throw new IllegalStateException(
                    getClass().getName() + "#onMeasure() did not set the "
                    + "measured dimension by calling setMeasuredDimension()");
            }
            mPrivateFlags |= PFLAG_LAYOUT_REQUIRED;
        }
        ...
    }
```

约定很严格：如果重写 `onMeasure()`，**必须**调用 `setMeasuredDimension()`，否则会抛出 `IllegalStateException`。

### 25.2.4 默认的 onMeasure()

基本的 `View.onMeasure()` 仅选择背景大小和最小大小中较大的一个：

```
Source: frameworks/base/core/java/android/view/View.java (line 28917)

    protected void onMeasure(int widthMeasureSpec, int heightMeasureSpec) {
        setMeasuredDimension(
            getDefaultSize(getSuggestedMinimumWidth(), widthMeasureSpec),
            getDefaultSize(getSuggestedMinimumHeight(), heightMeasureSpec));
    }
```

`getDefaultSize()` 对于 EXACTLY 和 AT_MOST 模式返回规范大小，对于 UNSPECIFIED 模式返回建议的最小值。这就是为什么一个未经重写 `onMeasure()` 的裸自定义 `View` 使用 `wrap_content` 时会填充其父视图。

### 25.2.5 ViewGroup 测量

`ViewGroup` 不直接重写 `onMeasure()`——它是抽象的，而是为子类提供辅助方法：

- **`measureChild(child, parentWidthSpec, parentHeightSpec)`**——根据父视图规范减去内边距创建子视图规范，然后调用 `child.measure()`。
- **`measureChildWithMargins(child, parentWidthSpec, widthUsed, parentHeightSpec, heightUsed)`**——类似于 `measureChild`，但额外考虑子视图的外边距以及已被其他子视图占用的空间。
- **`getChildMeasureSpec(parentSpec, padding, childDimension)`**——核心算法，将父视图的约束与子视图的 `LayoutParams` 维度结合，生成子视图的 `MeasureSpec`。

规范组合表：

| 父模式 | 子 LayoutParams | 结果模式 | 结果大小 |
|-------------|-------------------|-------------|-------------|
| EXACTLY | 精确 dp | EXACTLY | 子视图大小 |
| EXACTLY | match_parent | EXACTLY | 父视图大小 - 内边距 |
| EXACTLY | wrap_content | AT_MOST | 父视图大小 - 内边距 |
| AT_MOST | 精确 dp | EXACTLY | 子视图大小 |
| AT_MOST | match_parent | AT_MOST | 父视图大小 - 内边距 |
| AT_MOST | wrap_content | AT_MOST | 父视图大小 - 内边距 |
| UNSPECIFIED | 精确 dp | EXACTLY | 子视图大小 |
| UNSPECIFIED | match_parent | UNSPECIFIED | 0 |
| UNSPECIFIED | wrap_content | UNSPECIFIED | 0 |

### 25.2.6 View.layout() —— 定位

测量之后，`performLayout()` 将根视图定位在 (0, 0)：

```
Source: frameworks/base/core/java/android/view/ViewRootImpl.java (line 5554)

    host.layout(0, 0, host.getMeasuredWidth(), host.getMeasuredHeight());
```

`View.layout()`（第 26040 行）存储位置并调用 `onLayout()`：

```
Source: frameworks/base/core/java/android/view/View.java

    public void layout(int l, int t, int r, int b) {
        if ((mPrivateFlags3 & PFLAG3_MEASURE_NEEDED_BEFORE_LAYOUT) != 0) {
            onMeasure(mOldWidthMeasureSpec, mOldHeightMeasureSpec);
            mPrivateFlags3 &= ~PFLAG3_MEASURE_NEEDED_BEFORE_LAYOUT;
        }

        int oldL = mLeft;
        int oldT = mTop;
        int oldB = mBottom;
        int oldR = mRight;

        boolean changed = isLayoutModeOptical(mParent) ?
                setOpticalFrame(l, t, r, b) : setFrame(l, t, r, b);

        if (changed || (mPrivateFlags & PFLAG_LAYOUT_REQUIRED)
                == PFLAG_LAYOUT_REQUIRED) {
            onLayout(changed, l, t, r, b);
            ...
            // Notify OnLayoutChangeListeners
            if (li != null && li.mOnLayoutChangeListeners != null) {
                for (OnLayoutChangeListener listener : listenersCopy) {
                    listener.onLayoutChange(this, l, t, r, b,
                                            oldL, oldT, oldR, oldB);
                }
            }
        }
        mPrivateFlags &= ~PFLAG_FORCE_LAYOUT;
        mPrivateFlags3 |= PFLAG3_IS_LAID_OUT;
    }
```

注意重新测量的保护：如果视图是从测量缓存中提供的（`PFLAG3_MEASURE_NEEDED_BEFORE_LAYOUT`），则在布局之前再次调用 `onMeasure()` 以确保测量是最新的。

### 25.2.7 View.draw() —— 七个步骤

`View.draw()`（第 25493 行）按精确定义的顺序执行绘制：

```
Source: frameworks/base/core/java/android/view/View.java

    public void draw(@NonNull Canvas canvas) {
        /*
         * Draw traversal performs several drawing steps which must
         * be executed in the appropriate order:
         *
         *      1. Draw the background
         *      2. If necessary, save the canvas' layers to prepare
         *         for fading
         *      3. Draw view's content
         *      4. Draw children
         *      5. If necessary, draw the fading edges and restore layers
         *      6. Draw decorations (scrollbars for instance)
         *      7. If necessary, draw the default focus highlight
         */

        drawBackground(canvas);         // Step 1
        ...
        onDraw(canvas);                 // Step 3
        dispatchDraw(canvas);           // Step 4
        ...
        onDrawForeground(canvas);       // Step 6
        drawDefaultFocusHighlight(canvas); // Step 7
    }
```

```mermaid
graph TD
    A["1. drawBackground()"] --> B["2. Save canvas layers (if fading)"]
    B --> C["3. onDraw() - view content"]
    C --> D["4. dispatchDraw() - children"]
    D --> E["5. Draw fading edges (if saved)"]
    E --> F["6. onDrawForeground() - scrollbars, foreground"]
    F --> G["7. drawDefaultFocusHighlight()"]
    style C fill:#e1f5fe
    style D fill:#e8f5e9
```

对于 `ViewGroup`，`dispatchDraw()` 遍历子视图并对每个子视图调用 `drawChild()`，进而调用 `child.draw(canvas, this, ...)`。

### 25.2.8 PFLAG_SKIP_DRAW 优化

许多 `ViewGroup` 子类（如 `LinearLayout`、`FrameLayout`）自身没有自定义绘制——它们仅仅包含子视图。当 `ViewGroup` 没有背景、没有前景、也没有自定义绘制时，框架会设置 `PFLAG_SKIP_DRAW`，并且 `updateDisplayListIfDirty()` 会绕过 `draw()`，直接调用 `dispatchDraw()`：

```
Source: frameworks/base/core/java/android/view/View.java (line 24771)

    if ((mPrivateFlags & PFLAG_SKIP_DRAW) == PFLAG_SKIP_DRAW) {
        dispatchDraw(canvas);
        drawAutofilledHighlight(canvas);
        if (mOverlay != null && !mOverlay.isEmpty()) {
            mOverlay.getOverlayView().draw(canvas);
        }
    } else {
        draw(canvas);
    }
```

此优化非常重要：在典型的深层视图层次结构中，许多中间的 `ViewGroup` 节点跳过了大部分绘制管道。

### 25.2.9 requestLayout() 和 invalidate()

这两个方法触发重新渲染，但用途不同：

**`requestLayout()`** —— 表示视图的尺寸或位置可能已更改。它会向上遍历父视图链，在每个祖先上设置 `PFLAG_FORCE_LAYOUT`，直到到达 `ViewRootImpl`，然后调用 `scheduleTraversals()`。这会触发完整的测量-布局-绘制循环。

```
Source: frameworks/base/core/java/android/view/View.java (line 28723)

    public void requestLayout() {
        if (mMeasureCache != null) mMeasureCache.clear();
        ...
        // If this view is currently requesting layout while a layout pass is
        // running, route the request through ViewRootImpl so it can be deferred.
        ...
        mPrivateFlags |= PFLAG_FORCE_LAYOUT;
        mPrivateFlags |= PFLAG_INVALIDATED;

        if (mParent != null && !mParent.isLayoutRequested()) {
            mParent.requestLayout();
        }
    }
```

向上传播到父视图链，触发完整的测量-布局-绘制循环：

```mermaid
graph TB
    RL1["View.requestLayout()"] --> RL2["parent.requestLayout()"]
    RL2 --> RL3["...ancestors..."]
    RL3 --> RL4["ViewRootImpl.requestLayout()"]
    RL4 --> RL5["scheduleTraversals()"]
    RL5 --> RL6["MEASURE + LAYOUT + DRAW"]
```

**`invalidate()`** —— 表示视图的外观已更改，但尺寸和位置未变。它会将脏矩形向上传播到 `ViewRootImpl`，仅触发绘制阶段（无需测量或布局）。

```
Source: frameworks/base/core/java/android/view/View.java (line 21431, 21453)

    public void invalidate() {
        invalidate(true);
    }

    void invalidateInternal(int l, int t, int r, int b,
            boolean invalidateCache, boolean fullInvalidate) {
        ...
        mPrivateFlags |= PFLAG_DIRTY;
        if (invalidateCache) {
            mPrivateFlags |= PFLAG_INVALIDATED;
            mPrivateFlags &= ~PFLAG_DRAWING_CACHE_VALID;
        }
        // Propagate the damage rectangle to the parent view.
        final ViewParent p = mParent;
        if (p != null && ai != null && l < r && t < b) {
            final Rect damage = ai.mTmpInvalRect;
            damage.set(l, t, r, b);
            p.invalidateChild(this, damage);
        }
    }
```

损坏矩形向上传播到 `ViewRootImpl`，触发仅绘制阶段：

```mermaid
graph TB
    INV1["View.invalidate()"] --> INV2["parent.invalidateChild(this, dirty)"]
    INV2 --> INV3["...ancestors..."]
    INV3 --> INV4["ViewRootImpl.invalidateChildInParent()"]
    INV4 --> INV5["scheduleTraversals()"]
    INV5 --> INV6["DRAW only"]
```

### 25.2.10 performTraversals() —— 编排者

`ViewRootImpl.performTraversals()`（第 3924 行）是视图系统中最大的单个方法，跨越数百行。它编排整个渲染管道。在 Android 17 中，它接收帧的 VSYNC 时间戳（`performTraversals(long frameTimeNanos)`），以便动画、Choreographer 和帧率投票工作可以绑定到一个一致的帧时间：

```
Source: frameworks/base/core/java/android/view/ViewRootImpl.java

    private void performTraversals(long frameTimeNanos) {
        final View host = mView;
        if (host == null || !mAdded) return;
        ...
        mIsInTraversal = true;
        mWillDrawSoon = true;
        ...
        // Phase 0: Determine desired window size
        if (mFirst) {
            desiredWindowWidth = ...;  // From display or frame
            desiredWindowHeight = ...;
            host.dispatchAttachedToWindow(mAttachInfo, 0);
            dispatchApplyInsets(host);
        }
        ...
        // Phase 1: MEASURE
        if (layoutRequested) {
            windowSizeMayChange |= measureHierarchy(host, lp,
                resources, desiredWindowWidth, desiredWindowHeight, ...);
        }
        ...
        // Phase 1.5: Relayout window if size changed
        if (windowShouldResize || ...) {
            relayoutResult = relayoutWindow(params, ...);
            ...
        }
        ...
        // Phase 2: LAYOUT
        if (didLayout) {
            performLayout(lp, desiredWindowWidth, desiredWindowHeight);
        }
        ...
        // Phase 3: DRAW
        if (!cancelAndRedraw) {
            ... // perform the draw
        }
        ...
        mIsInTraversal = false;
    }
```

一个关键的微妙之处是 `performTraversals()` 可能调用 `measureHierarchy()` **两次**——一次在重新布局之前，一次在之后——如果窗口大小因测量而改变。这种两阶段行为确保视图在最后一次测量时看到最终的窗口尺寸。

### 25.2.11 performMeasure、performLayout 和 draw

这些是添加了跟踪的薄包装方法：

```
Source: frameworks/base/core/java/android/view/ViewRootImpl.java (line 5472)

    private void performMeasure(int childWidthMeasureSpec,
            int childHeightMeasureSpec) {
        if (mView == null) return;
        Trace.traceBegin(Trace.TRACE_TAG_VIEW, "measure");
        try {
            mView.measure(childWidthMeasureSpec, childHeightMeasureSpec);
        } finally {
            Trace.traceEnd(Trace.TRACE_TAG_VIEW);
        }
        mMeasuredWidth = mView.getMeasuredWidth();
        mMeasuredHeight = mView.getMeasuredHeight();
    }
```

```
Source: frameworks/base/core/java/android/view/ViewRootImpl.java (line 5538)

    private void performLayout(WindowManager.LayoutParams lp,
            int desiredWindowWidth, int desiredWindowHeight) {
        mInLayout = true;
        final View host = mView;
        ...
        host.layout(0, 0, host.getMeasuredWidth(),
                          host.getMeasuredHeight());
        mInLayout = false;
        // Handle requestLayout() calls that occurred during layout
        int numViewsRequestingLayout = mLayoutRequesters.size();
        if (numViewsRequestingLayout > 0) {
            // Second pass for views that called requestLayout during layout
            ...
            host.layout(0, 0, host.getMeasuredWidth(),
                              host.getMeasuredHeight());
        }
    }
```

第二次布局阶段处理视图在 `onLayout()` 期间调用 `requestLayout()` 的情况。这种情况会记录为警告，但为了向后兼容性而被容忍。

---
## 25.3 触摸事件分发

Android 中的触摸分发机制是框架中最微妙的组成部分之一。理解它需要追踪事件从系统服务中的 `InputDispatcher` 经过 `ViewRootImpl` 直到最深层子视图的完整路径。

### 25.3.1 MotionEvent 结构剖析

在跟踪分发链之前，我们必须理解 `MotionEvent` —— 承载所有触摸信息的对象：

```
Source: frameworks/base/core/java/android/view/MotionEvent.java (line 199)

    public final class MotionEvent extends InputEvent implements Parcelable {
```

单个 `MotionEvent` 可以同时包含**多个指针**（手指）的数据。每个指针具有：

- **指针 ID（Pointer ID）** —— 触摸生命周期的稳定标识符（在移动事件间保持不变）。
- **指针索引（Pointer Index）** —— 当前事件指针数组中的位置（可在事件间变化）。
- **X、Y 坐标** —— 在接收视图坐标空间中的位置。
- **压力、尺寸、触摸主轴/次轴（Pressure, Size, Touch Major/Minor）** —— 物理特性。
- **工具类型（Tool Type）** —— `TOOL_TYPE_FINGER`、`TOOL_TYPE_STYLUS`、`TOOL_TYPE_MOUSE`、`TOOL_TYPE_ERASER` 或 `TOOL_TYPE_PALM`。

**动作码：**

| 动作 | 值 | 含义 |
|------|----|------|
| `ACTION_DOWN` | 0 | 第一根手指触摸屏幕 |
| `ACTION_UP` | 1 | 最后一根手指抬起 |
| `ACTION_MOVE` | 2 | 一根或多根手指移动 |
| `ACTION_CANCEL` | 3 | 手势取消（例如父视图拦截） |
| `ACTION_OUTSIDE` | 4 | 触摸发生在窗口边界外 |
| `ACTION_POINTER_DOWN` | 5 + (索引 << 8) | 额外手指触摸 |
| `ACTION_POINTER_UP` | 6 + (索引 << 8) | 非最后一根手指抬起 |
| `ACTION_HOVER_MOVE` | 7 | 指针在不触摸时移动 |
| `ACTION_HOVER_ENTER` | 9 | 指针进入视图边界 |
| `ACTION_HOVER_EXIT` | 10 | 指针离开视图边界 |

`ACTION_POINTER_DOWN` 和 `ACTION_POINTER_UP` 动作将指针索引编码在高 8 位。使用 `getActionMasked()` 去除索引，使用 `getActionIndex()` 获取索引：

```java
int actionMasked = event.getActionMasked();  // e.g., ACTION_POINTER_DOWN
int pointerIndex = event.getActionIndex();   // e.g., 1
int pointerId = event.getPointerId(pointerIndex);  // Stable ID
```

**批处理（Batching）**：为了提高效率，在垂直同步帧之间的多个 `ACTION_MOVE` 样本会批处理到一个 `MotionEvent` 中。最新坐标在主事件中，历史样本可通过以下方式访问：

```java
int historySize = event.getHistorySize();
for (int h = 0; h < historySize; h++) {
    float historicalX = event.getHistoricalX(h);
    float historicalY = event.getHistoricalY(h);
    long historicalTime = event.getHistoricalEventTime(h);
}
```

### 25.3.2 ViewConfiguration 触摸常量

`ViewConfiguration` 提供了经过密度缩放的常量，用于控制整个框架中的触摸行为：

```
Source: frameworks/base/core/java/android/view/ViewConfiguration.java (line 50)
```

| 常量 | 默认值 | 用途 |
|------|:------:|------|
| `TAP_TIMEOUT` | 100 毫秒 | 确认轻触（与滚动区分）之前的延迟 |
| `DOUBLE_TAP_TIMEOUT` | 300 毫秒 | 双击事件之间的最大间隔 |
| `DOUBLE_TAP_MIN_TIME` | 40 毫秒 | 最小间隔（过滤意外双击） |
| `LONG_PRESS_TIMEOUT` | 400 毫秒 | 长按触发前的持续时间 |
| `PRESSED_STATE_DURATION` | 64 毫秒 | 按压视觉反馈的持续时间 |
| `MULTI_PRESS_TIMEOUT` | 300 毫秒 | 多击检测的间隔 |
| `KEY_REPEAT_TIMEOUT` | 400 毫秒 | 按键重复开始前的延迟 |
| `KEY_REPEAT_DELAY` | 50 毫秒 | 按键重复之间的间隔 |
| `SCROLL_BAR_FADE_DURATION` | 250 毫秒 | 滚动条淡出动画时间 |
| `SCROLL_BAR_DEFAULT_DELAY` | 300 毫秒 | 滚动条淡出前的延迟 |

经过缩放（与密度相关）的常量：

| 方法 | 默认值 (mdpi) | 用途 |
|------|:-------------:|------|
| `getScaledTouchSlop()` | 8 dp | 识别为拖动前的最小移动距离 |
| `getScaledDoubleTapSlop()` | 100 dp | 双击事件之间的最大距离 |
| `getScaledMinimumFlingVelocity()` | 50 dp/s | 快速滑动手势的最小速度 |
| `getScaledMaximumFlingVelocity()` | 8000 dp/s | 快速滑动的最大上限速度 |
| `getScaledOverscrollDistance()` | 0 dp | 过度滚动距离 |
| `getScaledOverflingDistance()` | 6 dp | 过度快速滑动距离 |
| `getScaledPagingTouchSlop()` | 16 dp | 分页手势的触摸斜率 |

这些常量在整个 `View.onTouchEvent()`、`ScrollView.onInterceptTouchEvent()`、`RecyclerView`、`ViewPager` 等中被使用，使手势识别在不同屏幕密度下表现一致。

### 25.3.3 MotionEvent 的旅程

```mermaid
sequenceDiagram
    participant ID as InputDispatcher (system_server)
    participant IC as InputChannel
    participant VRI as ViewRootImpl
    participant WCB as WindowInputEventReceiver
    participant DV as DecorView
    participant VG as ViewGroup
    participant V as Child View

    ID->>IC: sendInputEvent(MotionEvent)
    IC->>WCB: onInputEvent(event)
    WCB->>VRI: enqueueInputEvent(event)
    VRI->>VRI: deliverInputEvent(event)
    VRI->>VRI: ViewPostImeInputStage.processPointerEvent()
    VRI->>DV: dispatchPointerEvent(event)
    DV->>DV: dispatchTouchEvent(event)
    DV->>VG: dispatchTouchEvent(event)
    VG->>VG: onInterceptTouchEvent(event)?
    VG->>V: dispatchTouchEvent(event)
    V->>V: onTouchListener.onTouch()?
    V->>V: onTouchEvent(event)
```

### 25.3.4 ViewRootImpl 输入管道

`ViewRootImpl` 通过一系列 **InputStage** 对象处理输入事件，每个对象负责不同类别：

```mermaid
graph LR
    A["NativePreImeInputStage"] --> B["ViewPreImeInputStage"]
    B --> C["ImeInputStage"]
    C --> D["EarlyPostImeInputStage"]
    D --> E["NativePostImeInputStage"]
    E --> F["ViewPostImeInputStage"]
    F --> G["SyntheticInputStage"]
```

触摸事件流经 `ViewPostImeInputStage`，它调用 `mView.dispatchPointerEvent(event)`，最终调用根视图的 `dispatchTouchEvent()`。

### 25.3.5 View.dispatchTouchEvent()

对于叶子 `View` 对象，分发过程直接了当：

```
Source: frameworks/base/core/java/android/view/View.java (line 16932)

    public boolean dispatchTouchEvent(MotionEvent event) {
        if (event.isTargetAccessibilityFocus()) {
            if (!isAccessibilityFocusedViewOrHost()) {
                return false;
            }
            event.setTargetAccessibilityFocus(false);
        }
        boolean result = false;
        ...
        if (onFilterTouchEventForSecurity(event)) {
            result = performOnTouchCallback(event);
        }
        ...
        return result;
    }
```

`performOnTouchCallback()` 实现了优先级链：

1. **滚动条拖动** —— 如果事件发生在滚动条上，则处理。
2. **`OnTouchListener.onTouch()`** —— 如果设置了监听器且视图启用，则调用监听器。如果返回 `true`，则事件被消费。
3. **`onTouchEvent()`** —— 对点击、长按等的默认处理。

```
Source: frameworks/base/core/java/android/view/View.java (line 16978)

    private boolean performOnTouchCallback(MotionEvent event) {
        boolean handled = false;
        if ((mViewFlags & ENABLED_MASK) == ENABLED
                && handleScrollBarDragging(event)) {
            handled = true;
        }
        ListenerInfo li = mListenerInfo;
        if (li != null && li.mOnTouchListener != null
                && (mViewFlags & ENABLED_MASK) == ENABLED) {
            handled = li.mOnTouchListener.onTouch(this, event);
        }
        if (handled) return true;
        return onTouchEvent(event);
    }
```

### 25.3.6 ViewGroup.dispatchTouchEvent() —— 完整算法

`ViewGroup.dispatchTouchEvent()`（第 2756 行）实现了完整的触摸分发算法。这是 Android 中最关键的事件处理代码：

**第一步：在 ACTION_DOWN 时重置**

```
Source: frameworks/base/core/java/android/view/ViewGroup.java

    if (actionMasked == MotionEvent.ACTION_DOWN) {
        cancelAndClearTouchTargets(ev);
        resetTouchState();
    }
```

每个新手势都会干净地开始——旧的触摸目标被清除。

**第二步：检查是否拦截**

```
    final boolean intercepted;
    if (actionMasked == MotionEvent.ACTION_DOWN
            || mFirstTouchTarget != null) {
        final boolean disallowIntercept =
            (mGroupFlags & FLAG_DISALLOW_INTERCEPT) != 0;
        if (!disallowIntercept) {
            intercepted = onInterceptTouchEvent(ev);
        } else {
            intercepted = false;
        }
    } else {
        // No touch targets and not a DOWN -- keep intercepting
        intercepted = true;
    }
```

拦截检查仅在 `ACTION_DOWN` 或子视图已经在接收事件时运行。子视图可以调用 `parent.requestDisallowInterceptTouchEvent(true)` 来阻止父视图拦截（例如，垂直 `ScrollView` 内部的水平 `ViewPager`）。

**第三步：查找触摸目标（在 DOWN 时）**

```
    if (!canceled && !intercepted) {
        if (actionMasked == MotionEvent.ACTION_DOWN
                || (split && actionMasked == MotionEvent.ACTION_POINTER_DOWN)
                || actionMasked == MotionEvent.ACTION_HOVER_MOVE) {
            ...
            // Scan children from front to back
            for (int i = childrenCount - 1; i >= 0; i--) {
                final View child = ...;
                if (!child.canReceivePointerEvents()
                        || !isTransformedTouchPointInView(x, y, child, null)) {
                    continue;
                }
                ...
                if (dispatchTransformedTouchEvent(ev, false, child, idBits)) {
                    // Child wants the touch -- add to touch targets
                    newTouchTarget = addTouchTarget(child, idBitsToAssign);
                    alreadyDispatchedToNewTouchTarget = true;
                    break;
                }
            }
        }
    }
```

子视图按**从前往后**的顺序扫描（最高 Z 序优先，即子视图数组中索引最高的）。第一个从 `dispatchTransformedTouchEvent()` 返回 `true` 的子视图成为触摸目标。

**第四步：分发给触摸目标**

```
    if (mFirstTouchTarget == null) {
        // No child consumed it -- handle as ordinary view
        handled = dispatchTransformedTouchEvent(ev, canceled, null,
                TouchTarget.ALL_POINTER_IDS);
    } else {
        // Dispatch to existing touch targets
        TouchTarget target = mFirstTouchTarget;
        while (target != null) {
            final TouchTarget next = target.next;
            if (alreadyDispatchedToNewTouchTarget
                    && target == newTouchTarget) {
                handled = true;
            } else {
                final boolean cancelChild = ... || intercepted;
                if (dispatchTransformedTouchEvent(ev, cancelChild,
                        target.child, target.pointerIdBits)) {
                    handled = true;
                }
            }
            target = next;
        }
    }
```

`TouchTarget` 链表支持多点触摸：不同的指针可以路由到不同的子视图。

### 25.3.7 完整分发流程

```mermaid
flowchart TD
    Start["ViewGroup.dispatchTouchEvent()"] --> IsDown{ACTION_DOWN?}
    IsDown -->|Yes| ClearTargets["Clear touch targets<br/>Reset state"]
    IsDown -->|No| CheckIntercept
    ClearTargets --> CheckIntercept

    CheckIntercept{Check interception}
    CheckIntercept -->|"DOWN or has target<br/>& not disallowed"| CallIntercept["onInterceptTouchEvent()"]
    CheckIntercept -->|"No targets & not DOWN"| SetIntercepted["intercepted = true"]
    CheckIntercept -->|"disallowIntercept"| NotIntercepted["intercepted = false"]
    CallIntercept --> InterceptResult{Intercepted?}
    InterceptResult -->|Yes| SetIntercepted
    InterceptResult -->|No| NotIntercepted

    NotIntercepted --> IsNewPointer{"New pointer<br/>ACTION_DOWN?"}
    SetIntercepted --> DispatchTargets

    IsNewPointer -->|Yes| ScanChildren["Scan children front-to-back"]
    IsNewPointer -->|No| DispatchTargets

    ScanChildren --> ChildHit{"Child in bounds<br/>& can receive?"}
    ChildHit -->|No| NextChild["Try next child"]
    NextChild --> ChildHit
    ChildHit -->|Yes| DispatchToChild["dispatchTransformedTouchEvent(child)"]

    DispatchToChild --> ChildConsumed{Child returned true?}
    ChildConsumed -->|Yes| AddTarget["addTouchTarget(child)"]
    ChildConsumed -->|No| NextChild

    AddTarget --> DispatchTargets
    DispatchTargets["Dispatch to touch targets"]
    DispatchTargets --> HasTargets{mFirstTouchTarget != null?}
    HasTargets -->|No| SelfHandle["Handle as ordinary View<br/>(super.dispatchTouchEvent)"]
    HasTargets -->|Yes| LoopTargets["For each target:<br/>dispatchTransformedTouchEvent()"]

    SelfHandle --> Done["return handled"]
    LoopTargets --> Done
```

### 25.3.8 onInterceptTouchEvent()

默认的 `ViewGroup.onInterceptTouchEvent()` 几乎总是返回 `false`：

```
Source: frameworks/base/core/java/android/view/ViewGroup.java (line 3421)

    public boolean onInterceptTouchEvent(MotionEvent ev) {
        if (ev.isFromSource(InputDevice.SOURCE_MOUSE)
                && ev.getAction() == MotionEvent.ACTION_DOWN
                && ev.isButtonPressed(MotionEvent.BUTTON_PRIMARY)
                && isOnScrollbarThumb(ev.getX(), ev.getY())) {
            return true;
        }
        return false;
    }
```

滚动容器如 `ScrollView` 和 `RecyclerView` 会重写此方法以检测滚动手势，并从其子视图处拦截。

### 25.3.9 onTouchEvent() —— 点击与长按处理

`View.onTouchEvent()`（第 18447 行）实现了内置的点击、长按和触摸反馈手势识别：

```
Source: frameworks/base/core/java/android/view/View.java

    public boolean onTouchEvent(MotionEvent event) {
        final boolean clickable = ((viewFlags & CLICKABLE) == CLICKABLE
                || (viewFlags & LONG_CLICKABLE) == LONG_CLICKABLE)
                || (viewFlags & CONTEXT_CLICKABLE) == CONTEXT_CLICKABLE;

        if ((viewFlags & ENABLED_MASK) == DISABLED) {
            // A disabled view still consumes events if clickable
            return clickable;
        }

        if (mTouchDelegate != null) {
            if (mTouchDelegate.onTouchEvent(event)) return true;
        }

        if (clickable || (viewFlags & TOOLTIP) == TOOLTIP) {
            switch (action) {
                case MotionEvent.ACTION_UP:
                    // Check for tap, schedule performClick()
                    if (!mHasPerformedLongPress && !mIgnoreNextUpEvent) {
                        removeLongPressCallback();
                        if (!focusTaken) {
                            if (mPerformClick == null) {
                                mPerformClick = new PerformClick();
                            }
                            if (!post(mPerformClick)) {
                                performClickInternal();
                            }
                        }
                    }
                    break;

                case MotionEvent.ACTION_DOWN:
                    // Start long-press detection
                    if (isInScrollingContainer) {
                        mPrivateFlags |= PFLAG_PREPRESSED;
                        // Delayed pressed feedback
                        postDelayed(mPendingCheckForTap,
                            ViewConfiguration.getTapTimeout());
                    } else {
                        setPressed(true, x, y);
                        checkForLongClick(0, x, y, ...);
                    }
                    break;

                case MotionEvent.ACTION_CANCEL:
                    // Reset all state
                    ...
                    break;

                case MotionEvent.ACTION_MOVE:
                    // Check if still inside view bounds
                    ...
                    break;
            }
            return true;
        }
        return false;
    }
```

关键行为：

- **预按压（PREPRESSED）状态**：在滚动容器内部，按下视觉反馈会延迟 `ViewConfiguration.getTapTimeout()`（100 毫秒），以区分轻触与滚动开始。
- **长按检测**：通过 `CheckForLongPress` Runnable 在 `ViewConfiguration.getLongPressTimeout()` 后发布，其默认值为 `DEFAULT_LONG_PRESS_TIMEOUT = 400` 毫秒（可通过 `Settings.Secure.LONG_PRESS_TIMEOUT` 辅助功能设置覆盖）。
- **点击**：通过 `PerformClick` Runnable 发布而非直接调用，使得在点击处理器运行之前视图的视觉状态能够更新。

### 25.3.10 多点触摸与指针分裂

当设置了 `FLAG_SPLIT_MOTION_EVENTS`（自 API 11 以来默认设置）时，`ViewGroup` 可以将不同的指针 ID 路由到不同的子视图。`TouchTarget` 链表存储每个目标的指针 ID 位掩码：

```mermaid
graph LR
    subgraph TT["TouchTarget Chain"]
        T1["Target 1<br/>child: Button A<br/>pointerIds: 0x01"]
        T2["Target 2<br/>child: Button B<br/>pointerIds: 0x02"]
    end
    T1 -->|next| T2
    mFirstTouchTarget --> T1
```

在分发时，`dispatchTransformedTouchEvent()` 会分裂 `MotionEvent`，为每个目标子视图创建一个只包含相关指针的新事件。

### 25.3.11 嵌套滚动

现代 Android 使用**嵌套滚动**协议来协调父视图与子视图之间的滚动：

```mermaid
sequenceDiagram
    participant Child as Child (NestedScrollingChild)
    participant Parent as Parent (NestedScrollingParent)

    Child->>Parent: startNestedScroll(axes)
    Parent-->>Child: true (accepted)

    Note over Child: User drags finger
    Child->>Parent: dispatchNestedPreScroll(dx, dy, consumed, offset)
    Parent->>Parent: onNestedPreScroll(child, dx, dy, consumed)
    Note over Parent: Consume some of the scroll

    Child->>Child: Scroll by remaining amount
    Child->>Parent: dispatchNestedScroll(dxConsumed, dyConsumed, dxUnconsumed, dyUnconsumed)
    Parent->>Parent: onNestedScroll(child, ...)

    Note over Child: Finger lifted
    Child->>Parent: dispatchNestedPreFling(velocityX, velocityY)
    Child->>Parent: stopNestedScroll()
```

该协议允许例如 `CoordinatorLayout` 内部的 `RecyclerView` 与可折叠工具栏共享滚动。

---
## 25.4 ViewRootImpl：通往 WMS 的桥梁

`ViewRootImpl` 是客户端视图系统中最重要的类。它实现了 `ViewParent` 作为视图层次结构的最终父级，并通过 Binder 接口与 WindowManagerService 通信。

### 25.4.1 生命周期

```mermaid
stateDiagram-v2
    [*] --> Created: WindowManagerGlobal.addView
    Created --> ViewSet: setView decor, layoutParams
    ViewSet --> Active: requestLayout + addToDisplayAsUser
    Active --> Traversing: scheduleTraversals
    Traversing --> Active: performTraversals complete
    Active --> Stopped: activity paused
    Stopped --> Active: activity resumed
    Active --> Dying: removeView
    Dying --> [*]: doDie
```

### 25.4.2 scheduleTraversals() 与 Choreographer

`scheduleTraversals()` 是通往渲染管线的入口：

```
Source: frameworks/base/core/java/android/view/ViewRootImpl.java (line 3307)

    void scheduleTraversals() {
        checkThreadCompat();
        if (!mTraversalScheduled) {
            mTraversalScheduled = true;
            mTraversalBarrier = mQueue.postSyncBarrier();
            mChoreographer.postCallback(
                    Choreographer.CALLBACK_TRAVERSAL,
                    mTraversalRunnable, null);
            notifyRendererOfFramePending();
            pokeDrawLockIfNeeded();
        }
    }
```

此处发生了三个关键动作：

1. **同步屏障** —— `mQueue.postSyncBarrier()` 在 `MessageQueue` 中插入一个屏障，阻止同步消息运行。只有异步消息（如 VSYNC 回调）可以继续执行。这确保遍历在其他任何 handler 消息之前发生。

2. **Choreographer 回调** —— 遍历以 `CALLBACK_TRAVERSAL` 类型发布，该类型在 Choreographer 的帧处理中会在输入和动画回调之后执行。

3. **渲染器通知** —— `notifyRendererOfFramePending()` 告知 HWUI 即将产生一帧，使其能够做好准备。

### 25.4.3 Choreographer 帧处理

`Choreographer` 通过五种回调类型协调所有与帧相关的工作，并按严格顺序执行：

```
Source: frameworks/base/core/java/android/view/Choreographer.java (line 1201)

    mFrameInfo.markInputHandlingStart();
    doCallbacks(Choreographer.CALLBACK_INPUT);

    mFrameInfo.markAnimationsStart();
    doCallbacks(Choreographer.CALLBACK_ANIMATION);
    doCallbacks(Choreographer.CALLBACK_INSETS_ANIMATION);

    mFrameInfo.markPerformTraversalsStart();
    doCallbacks(Choreographer.CALLBACK_TRAVERSAL);

    doCallbacks(Choreographer.CALLBACK_COMMIT);
```

```mermaid
graph LR
    VSYNC["VSYNC Signal"] --> Input["CALLBACK_INPUT<br/>(input events)"]
    Input --> Anim["CALLBACK_ANIMATION<br/>(ValueAnimator etc.)"]
    Anim --> InsetsAnim["CALLBACK_INSETS_ANIMATION<br/>(IME show/hide)"]
    InsetsAnim --> Traversal["CALLBACK_TRAVERSAL<br/>(measure/layout/draw)"]
    Traversal --> Commit["CALLBACK_COMMIT<br/>(frame finalization)"]
```

| 回调类型 | 值 | 用途 |
|---------------|-------|---------|
| `CALLBACK_INPUT` | 0 | 处理待处理的输入事件 |
| `CALLBACK_ANIMATION` | 1 | 运行 `ValueAnimator` 的帧更新 |
| `CALLBACK_INSETS_ANIMATION` | 2 | 嵌条动画更新（例如输入法过渡） |
| `CALLBACK_TRAVERSAL` | 3 | `performTraversals()` —— 测量、布局、绘制 |
| `CALLBACK_COMMIT` | 4 | 帧提交；抖动修正 |

顺序很重要：输入先被处理，以便动画和遍历能反映最新的用户交互。

### 25.4.4 doTraversal() 桥梁

当 Choreographer 触发 `CALLBACK_TRAVERSAL` 时，它会调用 `mTraversalRunnable`：

```
Source: frameworks/base/core/java/android/view/ViewRootImpl.java (line 3347)

    void doTraversal(long frameTimeNanos) {
        if (mTraversalScheduled) {
            mTraversalScheduled = false;
            mQueue.removeSyncBarrier(mTraversalBarrier);
            performTraversals(frameTimeNanos);
        }
    }
```

在 Android 17 中，`doTraversal()` 携带由 `Choreographer` 提供的 VSYNC 帧时间（从帧数据中提取），并将其转发给 `performTraversals(long)`，以便整个遍历过程（包括帧率投票）使用单一、一致的帧时间戳。

同步屏障在 `performTraversals()` 运行*之前*被移除，允许遍历完成后处理正常消息。

### 25.4.5 窗口重新布局

在 `performTraversals()` 期间，如果窗口大小发生改变，ViewRootImpl 会调用 `relayoutWindow()`，这是一个对 `WindowManagerService` 的 Binder 调用：

```mermaid
sequenceDiagram
    participant VRI as ViewRootImpl
    participant WMS as WindowManagerService
    participant SF as SurfaceFlinger

    VRI->>WMS: relayoutWindow(params, ...)
    WMS->>WMS: Compute frames and insets
    WMS->>SF: createSurfaceControl() (if needed)
    WMS-->>VRI: result (frames, insets, surface)
    VRI->>VRI: Apply new frames
    VRI->>VRI: Continue with measure/layout/draw
```

结果中包含新的窗口框架、嵌条，以及如果窗口是新创建或重新创建时可能的新 `Surface`。

### 25.4.6 布局期间的 RequestLayout

`ViewRootImpl` 处理一种特殊情况：在布局过程中调用了 `requestLayout()`：

```
Source: frameworks/base/core/java/android/view/ViewRootImpl.java (line 5519)

    boolean requestLayoutDuringLayout(final View view) {
        if (!mLayoutRequesters.contains(view)) {
            mLayoutRequesters.add(view);
        }
        if (!mHandlingLayoutInLayoutRequest) {
            return true;  // First pass: let it proceed
        } else {
            return false;  // Second pass: post to next frame
        }
    }
```

在 `performLayout()` 中，第一次 `host.layout()` 调用之后，任何在布局期间调用 `requestLayout()` 的视图都会被收集，并触发**第二次布局传递**。如果在第二次传递中仍有视图请求布局，它们的请求会被发布到下一帧，以防止无限循环。

### 25.4.7 输入事件传递管道详解

`ViewRootImpl` 中的输入管道值得深入分析。当输入事件从 `InputDispatcher` 到达时，它会经过一系列 `InputStage` 对象。每个阶段可以：

1. **转发**事件到下一阶段。
2. **结束**事件（标记为已处理）。

这些阶段在 `setView()` 中构建：

```mermaid
graph TD
    subgraph "Pre-IME Stages"
        S1["NativePreImeInputStage<br/>(native key events)"]
        S2["ViewPreImeInputStage<br/>(dispatchKeyEventPreIme)"]
    end

    subgraph "IME Stage"
        S3["ImeInputStage<br/>(route to InputConnection)"]
    end

    subgraph "Post-IME Stages"
        S4["EarlyPostImeInputStage<br/>(handle system shortcuts)"]
        S5["NativePostImeInputStage<br/>(native fallback)"]
        S6["ViewPostImeInputStage<br/>(dispatchTouchEvent, dispatchKeyEvent)"]
        S7["SyntheticInputStage<br/>(trackball->DPAD, joystick->DPAD)"]
    end

    S1 --> S2 --> S3 --> S4 --> S5 --> S6 --> S7
```

对于触摸事件，`ViewPostImeInputStage` 是关键阶段。其 `processPointerEvent()` 方法调用：

1. `mView.dispatchPointerEvent(event)` —— 分发到视图层次结构。
2. 如果事件是 `DOWN`，则安排检查潜在指针捕获。
3. 如果启用了硬件加速并且事件涉及绘制，则使用 `mAttachInfo.mThreadedRenderer` 通知渲染线程。

对于按键事件，管道允许输入法在视图层次结构之前消耗按键。这就是为什么在 `EditText` 中输入不会触发 `Activity` 的 `onKeyDown()` —— 输入法阶段首先拦截了按键。

### 25.4.8 同步屏障机制

同步屏障是一种微妙但承担负载的机制。以下是详细的时间线：

```mermaid
sequenceDiagram
    participant App as App Code
    participant MQ as MessageQueue
    participant Choreo as Choreographer
    participant VRI as ViewRootImpl

    App->>App: textView.setText("Hello")
    App->>VRI: requestLayout() -> scheduleTraversals()
    VRI->>MQ: postSyncBarrier() [barrier token]
    VRI->>Choreo: postCallback(CALLBACK_TRAVERSAL, mTraversalRunnable)
    App->>MQ: handler.post(checkWidth)

    Note over MQ: Barrier blocks checkWidth (synchronous)
    Note over MQ: VSYNC arrives (asynchronous)

    Choreo->>VRI: mTraversalRunnable.run()
    VRI->>MQ: removeSyncBarrier(token)
    VRI->>VRI: performTraversals()
    Note over VRI: setText triggers re-measure, text has new width
    VRI->>VRI: Traversal complete

    Note over MQ: Barrier removed, checkWidth can run
    MQ->>App: checkWidth.run()
    Note over App: textView.getWidth() returns correct value
```

这保证任何在 `scheduleTraversals()` *之后* 发布到 handler 的 `Runnable` 都将在遍历完成*之后*执行。AOSP 源码中，`scheduleTraversals()` 内部（大约第 3315 行）有一条注释明确指出此行为“对公共 API 的正确性承担负载”，并以 `textView.setText(...)` / `getHandler().post(...)` 的实例演示了该契约。

### 25.4.9 帧率投票

`ViewRootImpl` 参与可变刷新率（Variable Refresh Rate, VRR）和自适应刷新率（Adaptive Refresh Rate, ARR）显示的帧率投票——Android 17 大大扩展了这一故事（参见第 25.13 节）。应用可以通过公开 API `View.setRequestedFrameRate(float)` 提示期望的刷新率：

```
Source: frameworks/base/core/java/android/view/View.java (line 35127)

    public void setRequestedFrameRate(float frameRate) { ... }
```

```java
// Request a specific high frame rate (a positive value is treated as Hz)
view.setRequestedFrameRate(120f);

// Or vote by category using the float sentinels on View:
view.setRequestedFrameRate(View.REQUESTED_FRAME_RATE_CATEGORY_HIGH);

// Reset to "no opinion" (the default)
view.setRequestedFrameRate(View.REQUESTED_FRAME_RATE_CATEGORY_DEFAULT);
```

`View` 侧的类别常量是*负浮点数哨兵值*，与投票被解析成的*整型* `Surface.FRAME_RATE_CATEGORY_*` 值不同：

```
Source: frameworks/base/core/java/android/view/View.java (line 5958)

    public static final float REQUESTED_FRAME_RATE_CATEGORY_DEFAULT       = Float.NaN;
    public static final float REQUESTED_FRAME_RATE_CATEGORY_NO_PREFERENCE  = -1;
    public static final float REQUESTED_FRAME_RATE_CATEGORY_LOW           = -2;
    public static final float REQUESTED_FRAME_RATE_CATEGORY_NORMAL        = -3;
    public static final float REQUESTED_FRAME_RATE_CATEGORY_HIGH          = -4;
```

在 `performTraversals()` 期间，`ViewRootImpl` 将每个视图的投票汇总为 `mPreferredFrameRateCategory` / `mPreferredFrameRate`（在 `ViewRootImpl.java` 第 1228 行附近声明的字段），并在报告给 SurfaceFlinger 之前将其解析为 `Surface` 整型类别之一：

| `Surface` 类别 | 值 | 典型用途 |
|--------------------|-------|-------------|
| `FRAME_RATE_CATEGORY_NO_PREFERENCE` | 1 | 无意见 |
| `FRAME_RATE_CATEGORY_LOW` | 2 | 静态内容、时钟小部件 |
| `FRAME_RATE_CATEGORY_NORMAL` | 3 | 常规 UI 交互 |
| `FRAME_RATE_CATEGORY_HIGH_HINT` | 4 | 提示高（中间）刷新率 |
| `FRAME_RATE_CATEGORY_HIGH` | 5 | 活动滚动、动画 |

这些整型值定义在 `frameworks/base/core/java/android/view/Surface.java`（第 315-346 行）。该机制通过当屏幕内容静止时降低刷新率来减少功耗，同时在滚动和动画时提升刷新率。

---
## 25.5 硬件加速：RenderNode 与 HWUI

自 Android 3.0 起（从 4.0 起对大多数窗口成为强制），Android 通过 **HWUI** 库（用 C++ 编写，位于 `frameworks/base/libs/hwui/`）实现**硬件加速渲染**。Java 侧的 API 围绕 `RenderNode` 和 `ThreadedRenderer` 构建。

### 25.5.1 架构概述

```mermaid
graph TB
    subgraph "UI Thread (App Process)"
        View["View Hierarchy"]
        Record["Record display lists<br/>(RecordingCanvas)"]
        RN["RenderNode tree"]
    end

    subgraph "Render Thread (App Process)"
        TR["ThreadedRenderer<br/>(HardwareRenderer)"]
        CanvasCtx["CanvasContext"]
        Pipeline["Vulkan/GL Pipeline"]
    end

    subgraph "SurfaceFlinger"
        SF["Compositor"]
        Display["Physical Display"]
    end

    View -->|"draw()"| Record
    Record --> RN
    RN -->|"syncAndDrawFrame()"| TR
    TR --> CanvasCtx
    CanvasCtx --> Pipeline
    Pipeline -->|"Buffer Queue"| SF
    SF --> Display
```

### 25.5.2 RenderNode —— 显示列表节点

每个 `View` 在 `mRenderNode` 中存储一个 `RenderNode`。`RenderNode` 包含：

- **显示列表** —— 由 `RecordingCanvas` 捕获的一系列已录制的绘制操作（绘制矩形、绘制文本、绘制位图等）。
- **属性** —— 变换（平移、旋转、缩放）、透明度（alpha）、裁剪、高度（elevation）、枢轴点等。这些属性可以 *无需* 重新录制显示列表而更改。

```
Source: frameworks/base/core/java/android/view/View.java (line 5804, 6034)

    final RenderNode mRenderNode;

    // In constructor:
    mRenderNode = RenderNode.create(getClass().getName(),
        new ViewAnimationHostBridge(this));
```

### 25.5.3 updateDisplayListIfDirty() —— 录制绘制命令

当某个视图需要重绘时，`updateDisplayListIfDirty()` 会重新录制其显示列表：

```
Source: frameworks/base/core/java/android/view/View.java (line 24306)

    public RenderNode updateDisplayListIfDirty() {
        final RenderNode renderNode = mRenderNode;
        if (!canHaveDisplayList()) return renderNode;

        if ((mPrivateFlags & PFLAG_DRAWING_CACHE_VALID) == 0
                || !renderNode.hasDisplayList()
                || mRecreateDisplayList) {

            if (renderNode.hasDisplayList() && !mRecreateDisplayList) {
                // Just need children to refresh their display lists
                mPrivateFlags |= PFLAG_DRAWN | PFLAG_DRAWING_CACHE_VALID;
                dispatchGetDisplayList();
                return renderNode;
            }

            mRecreateDisplayList = true;
            int width = mRight - mLeft;
            int height = mBottom - mTop;

            final RecordingCanvas canvas =
                renderNode.beginRecording(width, height);
            try {
                if ((mPrivateFlags & PFLAG_SKIP_DRAW) == PFLAG_SKIP_DRAW) {
                    dispatchDraw(canvas);
                } else {
                    draw(canvas);
                }
            } finally {
                renderNode.endRecording();
                setDisplayListProperties(renderNode);
            }
        }
        return renderNode;
    }
```

关键点：`RecordingCanvas` 实际上并不绘制到位图。取而代之的是，它将绘制命令记录到 `RenderNode` 的显示列表中。随后，在渲染线程上，HWUI 使用 Vulkan 或 OpenGL 重放这些命令。

### 25.5.4 无需重绘的属性动画

由于 `RenderNode` 将变换属性与显示列表分开存储，属性动画可以更新平移、透明度、旋转等，而无需重新录制显示列表。这就是为什么 `View.setTranslationX()`、`View.setAlpha()`、`View.setRotation()` 等方法如此高效 —— 它们直接更新 `RenderNode` 属性，渲染线程在合成时应用这些属性。

```mermaid
graph LR
    subgraph "Invalidate path (re-record)"
        INV["View.invalidate()"] --> UDLID["updateDisplayListIfDirty()"]
        UDLID --> BEGIN["beginRecording()"]
        BEGIN --> DRAW["draw(canvas)"]
        DRAW --> END["endRecording()"]
    end

    subgraph "Property animation path (no re-record)"
        ANIM["setTranslationX(100)"] --> PROP["mRenderNode.setTranslationX(100)"]
        PROP --> DIRTY["damageInParent()"]
        DIRTY --> FRAME["Next frame: just replay with new transform"]
    end
```

### 25.5.5 ThreadedRenderer

`ThreadedRenderer`（在 `ThreadedRenderer.java` 的第 67 行）继承自 `HardwareRenderer`，负责管理渲染线程：

```
Source: frameworks/base/core/java/android/view/ThreadedRenderer.java

    /**
     * Threaded renderer that proxies the rendering to a render thread.
     *
     * The UI thread can block on the RenderThread, but RenderThread must
     * never block on the UI thread.
     *
     * ThreadedRenderer creates an instance of RenderProxy. RenderProxy in
     * turn creates and manages a CanvasContext on the RenderThread.
     */
    public final class ThreadedRenderer extends HardwareRenderer {
```

这种分离是根本性的：

- **UI 线程**：执行测量、布局、录制显示列表。
- **渲染线程**：执行 OpenGL/Vulkan 命令，管理 GPU。

### 25.5.6 ViewRootImpl 中的 draw() 方法

`ViewRootImpl.draw()`（第 6161 行）在硬件渲染和软件渲染之间进行选择：

```
Source: frameworks/base/core/java/android/view/ViewRootImpl.java

    private boolean draw(boolean fullRedrawNeeded,
            @Nullable SurfaceSyncGroup activeSyncGroup, ...) {
        Surface surface = mSurface;
        if (!surface.isValid()) return false;
        ...
        if (!dirty.isEmpty() || mIsAnimating || accessibilityFocusDirty) {
            if (isHardwareEnabled()) {
                // Hardware path
                mAttachInfo.mThreadedRenderer.invalidateRoot();
                dirty.setEmpty();
                ...
                mAttachInfo.mThreadedRenderer.draw(mView, mAttachInfo, ...);
                ...
            } else {
                // Software path (fallback)
                drawSoftware(surface, mAttachInfo, ...);
            }
        }
    }
```

在硬件加速路径中：

1. 根 `RenderNode` 被标记为无效。
2. `ThreadedRenderer.draw()` 调用 `updateRootDisplayList()`，后者进而调用 `mView.updateDisplayListIfDirty()` 以重建脏显示列表。
3. `syncAndDrawFrame()` 将显示列表树同步到渲染线程，并启动 GPU 渲染。

### 25.5.7 软件渲染回退

当硬件加速不可用时（例如，对于 `LAYER_TYPE_SOFTWARE` 视图或某些画布操作），`drawSoftware()` 会锁定 `Surface` 以获取由 CPU 侧位图缓冲区支持的 `Canvas`：

```mermaid
graph TB
    subgraph "Hardware Accelerated"
        HW1["RecordingCanvas"] --> HW2["RenderNode (display list)"]
        HW2 --> HW3["Render Thread"]
        HW3 --> HW4["GPU (Vulkan/GL)"]
        HW4 --> HW5["Buffer Queue"]
    end

    subgraph "Software Rendering"
        SW1["Surface.lockCanvas()"] --> SW2["Bitmap-backed Canvas"]
        SW2 --> SW3["CPU rasterization"]
        SW3 --> SW4["Surface.unlockCanvasAndPost()"]
        SW4 --> SW5["Buffer Queue"]
    end

    HW5 --> SF["SurfaceFlinger"]
    SW5 --> SF
```

### 25.5.8 图层类型

视图支持三种图层类型：

| 图层类型 | 值 | 行为 |
|------------|-------|----------|
| `LAYER_TYPE_NONE` | 0 | 无离屏缓冲区（默认） |
| `LAYER_TYPE_SOFTWARE` | 1 | 渲染到 CPU 位图中 |
| `LAYER_TYPE_HARDWARE` | 2 | 渲染到 GPU 纹理中 |

硬件图层对于正在动画化（例如，淡入淡出透明度、平移）的复杂视图非常有用 —— 该视图被渲染一次到纹理中，然后每帧使用不同的变换属性对该纹理进行合成，从而避免重新录制显示列表。
## 25.6 窗口插入与裁切区域

### 25.6.1 WindowInsets

`WindowInsets` 封装了窗口中被系统界面（状态栏、导航栏、输入法、显示裁切区域）部分遮挡的区域：

```
Source: frameworks/base/core/java/android/view/WindowInsets.java (line 80)

    public final class WindowInsets {
        private final Insets[] mTypeInsetsMap;
        private final Insets[] mTypeMaxInsetsMap;
        private final boolean[] mTypeVisibilityMap;
        private final DisplayCutout mDisplayCutout;
        private final RoundedCorners mRoundedCorners;
        private final DisplayShape mDisplayShape;
        ...
    }
```

### 25.6.2 插入类型

`WindowInsets.Type` 类（第1891行）将所有插入类别定义为位标志：

```
Source: frameworks/base/core/java/android/view/WindowInsets.java

    public static final class Type {
        static final int STATUS_BARS           = 1 << 0;
        static final int NAVIGATION_BARS       = 1 << 1;
        static final int CAPTION_BAR           = 1 << 2;
        static final int IME                   = 1 << 3;
        static final int SYSTEM_GESTURES       = 1 << 4;
        static final int MANDATORY_SYSTEM_GESTURES = 1 << 5;
        static final int TAPPABLE_ELEMENT      = 1 << 6;
        static final int DISPLAY_CUTOUT        = 1 << 7;
        static final int SYSTEM_OVERLAYS       = 1 << 8;
    }
```

```mermaid
graph TD
    subgraph "WindowInsets Type Flags"
        SB["STATUS_BARS (bit 0)"]
        NB["NAVIGATION_BARS (bit 1)"]
        CB["CAPTION_BAR (bit 2)"]
        IME["IME (bit 3)"]
        SG["SYSTEM_GESTURES (bit 4)"]
        MSG["MANDATORY_SYSTEM_GESTURES (bit 5)"]
        TE["TAPPABLE_ELEMENT (bit 6)"]
        DC["DISPLAY_CUTOUT (bit 7)"]
        SO["SYSTEM_OVERLAYS (bit 8)"]
    end
```

### 25.6.3 插入分发链

插入从 `ViewRootImpl` 沿视图层级向下流动：

```mermaid
sequenceDiagram
    participant WMS as WindowManagerService
    participant VRI as ViewRootImpl
    participant DV as DecorView
    participant CFL as ContentFrameLayout
    participant AppView as App View

    WMS-->>VRI: New insets state
    VRI->>VRI: dispatchApplyInsets(host)
    VRI->>DV: dispatchApplyWindowInsets(insets)
    DV->>DV: onApplyWindowInsets(insets)
    Note over DV: Consume status bar insets
    DV->>CFL: dispatchApplyWindowInsets(remaining)
    CFL->>AppView: dispatchApplyWindowInsets(remaining)
    AppView->>AppView: onApplyWindowInsets(remaining)
```

分发使用 `View.dispatchApplyWindowInsets()` 方法：

```
Source: frameworks/base/core/java/android/view/View.java (line 13081)

    public WindowInsets dispatchApplyWindowInsets(WindowInsets insets) {
        try {
            mPrivateFlags3 |= PFLAG3_APPLYING_INSETS;
            if (mListenerInfo != null
                    && mListenerInfo.mOnApplyWindowInsetsListener != null) {
                return mListenerInfo.mOnApplyWindowInsetsListener
                    .onApplyWindowInsets(this, insets);
            } else {
                return onApplyWindowInsets(insets);
            }
        } finally {
            mPrivateFlags3 &= ~PFLAG3_APPLYING_INSETS;
        }
    }
```

监听器的优先级高于默认的 `onApplyWindowInsets()`。这是 Jetpack 库中 `ViewCompat.setOnApplyWindowInsetsListener()` 所使用的机制。

### 25.6.4 全屏显示与现代插入 API

从 Android 15 开始，系统强制使用全屏（edge-to-edge）渲染。应用必须使用现代 API 显式处理插入：

```java
// Modern approach (API 30+)
ViewCompat.setOnApplyWindowInsetsListener(view, (v, insets) -> {
    Insets systemBars = insets.getInsets(
        WindowInsetsCompat.Type.systemBars());
    v.setPadding(systemBars.left, systemBars.top,
                 systemBars.right, systemBars.bottom);
    return WindowInsetsCompat.CONSUMED;
});
```

### 25.6.5 显示裁切区域

`DisplayCutout`（定义于 `DisplayCutout.java`，第68行）描述了显示屏上摄像头凹口、打孔或其他硬件侵入所造成的非功能区域：

```mermaid
graph TD
    subgraph "Display with Cutout"
        StatusBar["Status Bar Area"]
        Cutout["Display Cutout<br/>(camera notch)"]
        Content["App Content Area"]
        NavBar["Navigation Bar"]
    end

    subgraph "DisplayCutout API"
        SafeInsets["getSafeInsetTop/Bottom/Left/Right()"]
        BoundingRects["getBoundingRects()"]
        WaterfallInsets["getWaterfallInsets()"]
    end

    Cutout --> SafeInsets
    Cutout --> BoundingRects
```

`layoutInDisplayCutoutMode` 属性控制窗口如何与裁切区域交互：

| 模式 | 行为 |
|------|------|
| `DEFAULT` | 竖屏时内容不布局在裁切区域 |
| `SHORT_EDGES` | 内容延伸到短边上的裁切区域 |
| `NEVER` | 内容从不延伸到裁切区域 |
| `ALWAYS` | 内容始终延伸到裁切区域 |

### 25.6.6 WindowInsets 动画

插入变化（例如输入法显示/隐藏）可以动画化。视图注册 `WindowInsetsAnimation.Callback` 以参与动画：

```mermaid
sequenceDiagram
    participant System as System/IME
    participant VRI as ViewRootImpl
    participant View as App View

    System->>VRI: Insets changing (IME showing)
    VRI->>View: onPrepare(animation)
    Note over View: Snapshot current state

    VRI->>View: onStart(animation, bounds)
    Note over View: Prepare for animation

    loop Each frame
        VRI->>View: onProgress(insets, runningAnimations)
        Note over View: Interpolate layout
    end

    VRI->>View: onEnd(animation)
    Note over View: Finalize state
```

### 25.6.7 圆角与显示屏形状

现代设备拥有圆角显示屏。`WindowInsets` 内部的 `RoundedCorners` 对象提供圆角半径，`DisplayShape` 提供显示屏的实际形状路径：

```java
WindowInsets insets = view.getRootWindowInsets();
RoundedCorner topLeft = insets.getRoundedCorner(
    RoundedCorner.POSITION_TOP_LEFT);
if (topLeft != null) {
    int radius = topLeft.getRadius();
    Point center = topLeft.getCenter();
}
```

---
## 25.7 焦点与键盘导航

### 25.7.1 焦点模型（Focus Model）

Android 的焦点系统支持两种模式：

1. **触摸模式（Touch mode）**——没有视图拥有可见焦点；轻触可直接激活视图。只有设置了 `focusableInTouchMode` 的视图才能获得焦点。
2. **非触摸模式（Non-touch mode）**（D-pad、键盘、轨迹球）——单个视图拥有可见焦点，以高亮显示。方向键在视图之间移动焦点。

```mermaid
stateDiagram-v2
    [*] --> TouchMode: Screen touched
    [*] --> NonTouchMode: D-pad/keyboard input

    TouchMode --> NonTouchMode: D-pad pressed
    NonTouchMode --> TouchMode: Screen touched

    state TouchMode {
        NoVisibleFocus: No visible focus ring
        FocusableInTouchMode: Only focusableInTouchMode views get focus
    }

    state NonTouchMode {
        VisibleFocus: Focus ring visible
        ArrowNavigation: D-pad moves focus
    }
```

### 25.7.2 使用 FocusFinder 进行焦点搜索

当用户按下方向键时，`View.focusSearch()` 将工作委托给 `FocusFinder`，后者采用空间算法查找下一个可聚焦视图：

```
Source: frameworks/base/core/java/android/view/View.java (line 15022)

    public View focusSearch(@FocusRealDirection int direction) {
        if (mParent != null) {
            return mParent.focusSearch(this, direction);
        } else {
            return null;
        }
    }
```

`FocusFinder`（`FocusFinder.java` 第 38 行）使用以下算法：

1. 收集层级结构中的所有可聚焦视图。
2. 对于每个候选视图，基于与当前焦点视图的空间关系计算一个**距离度量（distance metric）**。
3. 该度量考虑：
   - 候选视图是否在搜索方向上。
   - "射束（beam）"——从当前焦点沿搜索方向投射出的矩形。
   - 两个矩形边缘/中心之间的距离。
4. 最近的候选视图胜出。

```mermaid
graph TB
    subgraph "Focus Search Algorithm"
        Current["Currently focused view"]
        Beam["Project beam in direction"]
        Candidates["Collect focusable candidates"]
        InBeam["Filter: candidates in beam"]
        Closest["Select closest by weighted distance"]
    end

    Current --> Beam
    Beam --> Candidates
    Candidates --> InBeam
    InBeam --> Closest
```

### 25.7.3 焦点方向常量

| 常量 | 值 | 方向 |
|----------|-------|-----------|
| `FOCUS_LEFT` | 17 | 左 |
| `FOCUS_UP` | 33 | 上 |
| `FOCUS_RIGHT` | 66 | 右 |
| `FOCUS_DOWN` | 130 | 下 |
| `FOCUS_FORWARD` | 2 | 按 Tab 顺序的下一个 |
| `FOCUS_BACKWARD` | 1 | 按 Tab 顺序的上一个 |

### 25.7.4 ViewGroup 焦点策略（Focus Strategy）

`ViewGroup` 通过 `setDescendantFocusability()` 提供三种焦点策略：

```
Source: frameworks/base/core/java/android/view/ViewGroup.java (line 3446)

    public boolean requestFocus(int direction,
            Rect previouslyFocusedRect) {
        int descendantFocusability = getDescendantFocusability();
        boolean result;
        switch (descendantFocusability) {
            case FOCUS_BLOCK_DESCENDANTS:
                result = super.requestFocus(direction, ...);
                break;
            case FOCUS_BEFORE_DESCENDANTS:
                result = super.requestFocus(direction, ...)
                    || onRequestFocusInDescendants(direction, ...);
                break;
            case FOCUS_AFTER_DESCENDANTS:
                result = onRequestFocusInDescendants(direction, ...)
                    || super.requestFocus(direction, ...);
                break;
        }
        return result;
    }
```

| 策略 | 行为 |
|----------|----------|
| `FOCUS_BEFORE_DESCENDANTS` | 父视图优先于子视图尝试获得焦点 |
| `FOCUS_AFTER_DESCENDANTS` | 子视图优先获得焦点（默认） |
| `FOCUS_BLOCK_DESCENDANTS` | 子视图永远不会获得焦点 |

### 25.7.5 键盘导航群组（Keyboard Navigation Clusters）

API 26 引入了**键盘导航群组（keyboard navigation clusters）**，用于对相关视图进行分组。当用户按下 Tab 键时，焦点在群组之间移动。在群组内部，方向键在单个视图之间导航：

```mermaid
graph LR
    subgraph "Cluster A (Toolbar)"
        Back["Back"]
        Title["Title"]
        Menu["Menu"]
    end

    subgraph "Cluster B (Content)"
        Item1["Item 1"]
        Item2["Item 2"]
        Item3["Item 3"]
    end

    subgraph "Cluster C (FAB)"
        FAB["FAB Button"]
    end

    ClusterA -->|Tab| ClusterB
    ClusterB -->|Tab| ClusterC
    ClusterC -->|Tab| ClusterA
```

通过设置 `android:keyboardNavigationCluster="true"`，`ViewGroup` 可以成为一个群组。

### 25.7.6 默认焦点

在群组（或整个层级结构）内，可以通过 `android:focusedByDefault="true"` 将某个视图标记为**默认焦点（default focus）**。当焦点进入一个群组时，会首先移动到默认焦点视图。

---
## 25.8 无障碍功能集成

### 25.8.1 无障碍桥接器（The Accessibility Bridge）

Android 的无障碍系统从视图层次结构构建一个并行的 `AccessibilityNodeInfo` 对象树。无障碍服务（TalkBack、Switch Access 等）读取并与该树交互：

```mermaid
graph TB
    subgraph "App Process"
        ViewTree["View Hierarchy"]
        ANI["AccessibilityNodeInfo tree"]
    end

    subgraph "system_server"
        AMS_a["AccessibilityManagerService"]
    end

    subgraph "Accessibility Service Process"
        TalkBack["TalkBack / Switch Access"]
    end

    ViewTree -->|"createAccessibilityNodeInfo()"| ANI
    ANI -->|Binder| AMS_a
    AMS_a -->|Binder| TalkBack
    TalkBack -->|"performAction()"| AMS_a
    AMS_a -->|"performAccessibilityAction()"| ViewTree
```

### 25.8.2 createAccessibilityNodeInfo()

每个视图按需创建其无障碍表示：

```
Source: frameworks/base/core/java/android/view/View.java (line 9564)

    public AccessibilityNodeInfo createAccessibilityNodeInfo() {
        if (mAccessibilityDelegate != null) {
            return mAccessibilityDelegate
                .createAccessibilityNodeInfo(this);
        } else {
            return createAccessibilityNodeInfoInternal();
        }
    }

    public AccessibilityNodeInfo createAccessibilityNodeInfoInternal() {
        AccessibilityNodeProvider provider = getAccessibilityNodeProvider();
        if (provider != null) {
            return provider.createAccessibilityNodeInfo(
                AccessibilityNodeProvider.HOST_VIEW_ID);
        } else {
            AccessibilityNodeInfo info = AccessibilityNodeInfo.obtain(this);
            onInitializeAccessibilityNodeInfo(info);
            return info;
        }
    }
```

### 25.8.3 onInitializeAccessibilityNodeInfo()

基础实现从视图状态中设置许多属性：

```
Source: frameworks/base/core/java/android/view/View.java (line 9620)

    @CallSuper
    public void onInitializeAccessibilityNodeInfo(
            AccessibilityNodeInfo info) {
        // Sets: parent, bounds, package, class, content description,
        // enabled, clickable, focusable, focused, long-clickable,
        // selected, context-clickable, etc.
    }
```

子类重写此方法以添加特定领域的信息：

- `TextView` 添加文本内容、选择、输入类型。
- `SeekBar` 添加范围信息（最小值、最大值、当前值）。
- `RecyclerView` 添加集合信息（行/列数）。

### 25.8.4 AccessibilityNodeProvider

对于表示复杂虚拟层次结构的视图（例如自定义日历网格、自定义数字选择器），`AccessibilityNodeProvider` 允许公开不对应实际 `View` 对象的虚拟子节点：

```mermaid
graph TD
    subgraph "Custom Calendar View"
        RealView["CalendarView (single View)"]
        VP1["Virtual: Day 1"]
        VP2["Virtual: Day 2"]
        VP3["Virtual: ..."]
        VP30["Virtual: Day 30"]
    end

    RealView -->|AccessibilityNodeProvider| VP1
    RealView -->|AccessibilityNodeProvider| VP2
    RealView -->|AccessibilityNodeProvider| VP3
    RealView -->|AccessibilityNodeProvider| VP30
```

### 25.8.5 无障碍操作（Accessibility Actions）

视图公开无障碍服务可以执行的操作：

| 操作 | 描述 |
|------|------|
| `ACTION_CLICK` | 执行点击 |
| `ACTION_LONG_CLICK` | 执行长按 |
| `ACTION_SCROLL_FORWARD` | 向前滚动内容 |
| `ACTION_SCROLL_BACKWARD` | 向后滚动内容 |
| `ACTION_SET_TEXT` | 在可编辑视图中设置文本 |
| `ACTION_SELECT` | 选择视图 |
| `ACTION_FOCUS` | 请求输入焦点 |
| `ACTION_ACCESSIBILITY_FOCUS` | 请求无障碍焦点 |

可以为特定领域的交互添加自定义操作：

```java
info.addAction(new AccessibilityAction(
    R.id.action_archive, "Archive message"));
```

### 25.8.6 内容描述和活动区域（Live Regions）

两个关键的无障碍属性：

- **`contentDescription`** —— 为没有固有文本的视图（例如 `ImageButton`）提供的文本标签。TalkBack 会读出此内容。
- **`accessibilityLiveRegion`** —— 标记内容动态变化且应被播报的视图。活动区域（Live Regions）分以下类型：
  - `ACCESSIBILITY_LIVE_REGION_NONE`（默认）—— 不播报。
  - `ACCESSIBILITY_LIVE_REGION_POLITE` —— 空闲时播报。
  - `ACCESSIBILITY_LIVE_REGION_ASSERTIVE` —— 立即播报。

### 25.8.7 无障碍事件（Accessibility Events）

视图发送无障碍事件以通知服务状态变化：

```mermaid
sequenceDiagram
    participant View
    participant VRI as ViewRootImpl
    participant AMgr as AccessibilityManager
    participant AMS_a as AccessibilityManagerService
    participant Service as TalkBack

    View->>AMgr: sendAccessibilityEvent(TYPE_VIEW_CLICKED)
    AMgr->>AMS_a: sendAccessibilityEvent(event)
    AMS_a->>Service: onAccessibilityEvent(event)
    Service->>Service: Announce "Button, double-tap to activate"
```

常见事件类型：

- `TYPE_VIEW_CLICKED` —— 视图被点击。
- `TYPE_VIEW_FOCUSED` —— 视图获得焦点。
- `TYPE_VIEW_TEXT_CHANGED` —— 可编辑视图中的文本发生变化。
- `TYPE_WINDOW_CONTENT_CHANGED` —— 视图层次结构发生变化。
- `TYPE_VIEW_SCROLLED` —— 可滚动视图被滚动。

---
## 25.9 LayoutInflater: XML 到视图

### 25.9.1 概述

`LayoutInflater`（布局填充器）在运行时将 XML 布局资源转换为 `View`（视图）对象。它是 `res/layout/` 中声明式 XML 文件与内存中程序化视图层次结构之间的桥梁。

```
Source: frameworks/base/core/java/android/view/LayoutInflater.java (line 74)

    public abstract class LayoutInflater {
        protected final Context mContext;
        private Factory mFactory;
        private Factory2 mFactory2;
        private Factory2 mPrivateFactory;
        ...
    }
```

### 25.9.2 填充过程

```mermaid
sequenceDiagram
    participant App as Application Code
    participant LI as LayoutInflater
    participant XML as XmlPullParser
    participant Factory as Factory/Factory2
    participant View as View instance

    App->>LI: inflate(R.layout.activity_main, root)
    LI->>LI: inflate(parser, root, attachToRoot)
    LI->>XML: advanceToRootNode()
    LI->>XML: getName() -> "LinearLayout"

    alt Is <merge> tag
        LI->>LI: rInflate(parser, root, ...)
    else Normal tag
        LI->>LI: createViewFromTag(root, name, attrs)
        alt Factory2 set
            LI->>Factory: onCreateView(parent, name, context, attrs)
        else Factory set
            LI->>Factory: onCreateView(name, context, attrs)
        else No factory
            LI->>LI: onCreateView(name, attrs) or createView(name, prefix, attrs)
        end
        Factory-->>LI: View or null
        LI->>LI: rInflateChildren(parser, temp, attrs, true)
        Note over LI: Recursively inflate children
    end

    LI->>LI: Apply LayoutParams from root if provided
    LI-->>App: Inflated View hierarchy
```

### 25.9.3 `inflate()` 方法

```
Source: frameworks/base/core/java/android/view/LayoutInflater.java (line 509)

    public View inflate(XmlPullParser parser, ViewGroup root,
            boolean attachToRoot) {
        synchronized (mConstructorArgs) {
            ...
            final String name = parser.getName();

            if (TAG_MERGE.equals(name)) {
                if (root == null || !attachToRoot) {
                    throw new InflateException(
                        "<merge /> can be used only with a valid "
                        + "ViewGroup root and attachToRoot=true");
                }
                rInflate(parser, root, inflaterContext, attrs, false);
            } else {
                final View temp = createViewFromTag(
                    root, name, inflaterContext, attrs);
                ViewGroup.LayoutParams params = null;
                if (root != null) {
                    params = root.generateLayoutParams(
                        inflaterContext, attrs);
                    if (!attachToRoot) {
                        temp.setLayoutParams(params);
                    }
                }
                rInflateChildren(parser, temp, attrs, true);
                if (root != null && attachToRoot) {
                    root.addView(temp, params);
                }
                if (root == null || !attachToRoot) {
                    result = temp;
                }
            }
            return result;
        }
    }
```

关键行为：

- 如果提供了 `root` 且 `attachToRoot` 为 `true`，则通过 `addView()` 将填充后的视图添加到 `root` 中。
- 如果提供了 `root` 但 `attachToRoot` 为 `false`，则 `root` 仅用于生成正确的 `LayoutParams`（布局参数）。
- 如果 `root` 为 `null`，则填充后的视图没有 `LayoutParams` —— 这是常见的 Bug 来源。

### 25.9.4 视图构造

`createViewFromTag()` 将标签名称解析为 `View` 类并进行实例化。解析顺序如下：

1. **`Factory2.onCreateView()`** —— 如果设置了 `Factory2`（例如由 `AppCompatActivity` 设置），则优先调用。这就是 XML 中的 `<Button>` 在运行时变成 `AppCompatButton` 的方式。
2. **`Factory.onCreateView()`** —— 遗留回调。
3. **`mPrivateFactory`** —— 系统内部视图使用。
4. **`onCreateView()`** —— 处理没有包前缀的视图，通过添加前缀 `"android.view."` 或 `"android.widget."` 实现。
5. **`createView()`** —— 使用反射查找匹配 `(Context, AttributeSet)` 的构造函数，并将其缓存到 `sConstructorMap` 中。

```
Source: frameworks/base/core/java/android/view/LayoutInflater.java

    static final Class<?>[] mConstructorSignature = new Class[] {
        Context.class, AttributeSet.class};

    private static final HashMap<String, Constructor<? extends View>>
        sConstructorMap = new HashMap<>();
```

构造函数缓存（`sConstructorMap`）是静态的，在进程中的所有 `LayoutInflater` 实例之间共享，这使得后续填充操作更快。

### 25.9.5 特殊标签

| 标签 | 行为 |
|-----|------|
| `<merge>` | 将子视图直接扁平化到父视图中，避免额外嵌套层级 |
| `<include>` | 内联包含另一个布局文件 |
| `<requestFocus>` | 请求父视图获取焦点 |
| `<tag>` | 在父视图上设置标签 |
| `<blink>` | 1995 年的彩蛋 —— 创建一个闪烁容器 |

### 25.9.6 异步布局填充

`AsyncLayoutInflater`（来自 Jetpack）在后台线程执行填充，并通过回调将结果传递到 UI 线程。这可以避免复杂布局导致主线程卡顿：

```java
AsyncLayoutInflater inflater = new AsyncLayoutInflater(this);
inflater.inflate(R.layout.complex_layout, container,
    (view, resId, parent) -> {
        parent.addView(view);
    });
```

局限性：异步填充不能用于在构造期间访问 `Looper` 的视图，不能与 `<merge>` 标签一起使用，也不能与需要 UI 线程的 `Factory` 回调一起使用。

### 25.9.7 `rInflate()` 与递归处理

递归填充由 `rInflate()` 和 `rInflateChildren()` 处理：

```mermaid
flowchart TD
    Start["rInflateChildren(parser, parent, attrs)"] --> Loop{"More XML elements?"}
    Loop -->|Yes| ReadTag["Read tag name"]
    ReadTag --> IsRequestFocus{Is requestFocus?}
    IsRequestFocus -->|Yes| RF["parent.restoreDefaultFocus()"]
    RF --> Loop
    IsRequestFocus -->|No| IsTag{Is tag?}
    IsTag -->|Yes| ParseTag["parseViewTag(parent, child, attrs)"]
    ParseTag --> Loop
    IsTag -->|No| IsInclude{Is include?}
    IsInclude -->|Yes| ProcessInclude["parseInclude(parser, context, parent, attrs)"]
    ProcessInclude --> Loop
    IsInclude -->|No| IsMerge{Is merge?}
    IsMerge -->|Yes| Error["throw InflateException<br/>(merge only at root)"]
    IsMerge -->|No| CreateChild["createViewFromTag(parent, name, context, attrs)"]
    CreateChild --> GenParams["parent.generateLayoutParams(attrs)"]
    GenParams --> Recurse["rInflateChildren(parser, child, attrs)"]
    Recurse --> AddChild["parent.addView(child, params)"]
    AddChild --> Loop
    Loop -->|No| Done["return"]
```

每个子元素都会触发递归下降。`XmlPullParser` 自动跟踪深度，因此递归自然地匹配 XML 嵌套结构。

### 25.9.8 Include 标签与布局复用

`<include>` 标签内联合并另一个布局文件。包含处理过程：

1. 读取 `layout` 属性以获取引用的布局资源。
2. 获取所包含布局的 `XmlResourceParser`。
3. 应用任何覆盖属性（例如，`<include>` 上的 `android:layout_width` 覆盖所包含布局的根元素）。
4. 递归地将所包含布局填充到当前父视图中。

```xml
<!-- main_layout.xml -->
<LinearLayout ...>
    <include
        layout="@layout/toolbar"
        android:layout_width="match_parent"
        android:layout_height="wrap_content" />
    <!-- More views -->
</LinearLayout>

<!-- toolbar.xml -->
<Toolbar
    android:layout_width="match_parent"
    android:layout_height="?attr/actionBarSize" />
```

重要：`<include>` 不会创建额外的视图节点 —— 所包含布局的根元素直接替换 `<include>` 标签。

### 25.9.9 Merge 标签与层级扁平化

`<merge>` 标签用于消除被包含布局中不必要的根 `ViewGroup`：

```xml
<!-- Without merge: adds extra FrameLayout -->
<FrameLayout>
    <TextView ... />
    <Button ... />
</FrameLayout>

<!-- With merge: children added directly to parent -->
<merge>
    <TextView ... />
    <Button ... />
</merge>
```

当 `<merge>` 布局被包含到父布局中时，其子视图直接添加到父视图中，没有中间容器。这减少了视图层次结构的深度，提高了测量/布局性能。

约束：`<merge>` 只能用作布局文件的根标签，并且在填充时需要设置 `attachToRoot=true`。

### 25.9.10 填充期间的主题覆盖

每个视图标签都可以指定 `android:theme` 属性，为该子树创建一个 `ContextThemeWrapper`：

```xml
<Button
    android:theme="@style/ThemeOverlay.AppCompat.Dark"
    android:text="Dark Button" />
```

在填充期间，如果找到 `theme` 属性，填充器会创建一个新的 `ContextThemeWrapper` 并用于构造视图。这使得同一布局的不同部分可以具有不同主题（例如，在浅色 Activity 中的深色工具栏）。

### 25.9.11 预编译布局（已移除）

大约在 Android 10 中，AOSP 尝试了*预编译布局*：在构建时，一个工具会生成直接填充布局的代码，跳过运行时的 `XmlPullParser` 和基于反射的视图构造。在运行时，`LayoutInflater` 会调用生成的填充器，如果不可用则回退到 XML 解析。

该功能从未广泛使用，此后已从平台中**移除**。当前源码中残留的痕迹是 `frameworks/base/core/java/android/view/LayoutInflater.java`（大约在第 930 行）中的一个关于 `@hide` 的 `createView(Context, String, String, AttributeSet)` 重载的注释，其中提到它「最初供预编译布局内部使用，但预编译布局已被删除」。因此，在 Android 17 中，每次填充都通过本节描述的标准 `XmlPullParser` 路径进行：

```mermaid
graph LR
    XML["XML Layout Resource"] --> Parser["XmlResourceParser<br/>(runtime)"]
    Parser --> Inflater["LayoutInflater.inflate()"]
    Inflater --> Factory["Factory2 / createViewFromTag()"]
    Factory --> ViewTree["View Hierarchy"]
```

对于填充性能的实际结论并未改变：框架依赖静态的 `sConstructorMap` 缓存（第 25.9.4 节）以及诸如 View Binding（第 25.9.12 节）之类的工具，而不是预编译布局的快速路径。

### 25.9.12 View Binding 与 Data Binding

现代 Android 开发通常避免直接使用 `findViewById()`，而是采用：

- **View Binding（视图绑定）** —— 为每个布局文件生成一个绑定类，其中包含所有具有 ID 的视图的类型化引用。无反射，无运行时开销。
- **Data Binding（数据绑定）** —— 生成绑定代码，观察 `LiveData` 或 `Observable` 对象，并自动更新视图。

这两种编译时工具都会在底层调用 `LayoutInflater.inflate()`，然后进行类型转换并缓存视图引用。

---
## 25.10 自定义视图

### 25.10.1 自定义视图契约

创建自定义「视图（View）」需要理解并实现正确的回调。最小契约：

```mermaid
graph TD
    subgraph "Must Implement"
        Constructor["Constructor(Context, AttributeSet)"]
        OnMeasure["onMeasure(widthSpec, heightSpec)"]
        OnDraw["onDraw(Canvas)"]
    end

    subgraph "Often Override"
        OnLayout["onLayout() (ViewGroups only)"]
        OnTouch["onTouchEvent(MotionEvent)"]
        OnSizeChanged["onSizeChanged(w, h, oldW, oldH)"]
        SaveRestore["onSaveInstanceState() / onRestoreInstanceState()"]
    end

    subgraph "Performance"
        Invalidate["invalidate() for visual changes"]
        RequestLayout["requestLayout() for size changes"]
    end
```

### 25.10.2 构造器模式

自定义视图在 XML 填充时需要至少两个构造器：

```java
public class PieChart extends View {
    private Paint mPaint;
    private RectF mOvalBounds;

    // Programmatic construction
    public PieChart(Context context) {
        this(context, null);
    }

    // XML inflation
    public PieChart(Context context, @Nullable AttributeSet attrs) {
        this(context, attrs, 0);
    }

    // XML inflation with default style
    public PieChart(Context context, @Nullable AttributeSet attrs,
            int defStyleAttr) {
        super(context, attrs, defStyleAttr);
        init(context, attrs);
    }

    private void init(Context context, AttributeSet attrs) {
        mPaint = new Paint(Paint.ANTI_ALIAS_FLAG);
        mOvalBounds = new RectF();

        // Read custom attributes
        if (attrs != null) {
            TypedArray a = context.obtainStyledAttributes(
                attrs, R.styleable.PieChart);
            mPaint.setColor(a.getColor(
                R.styleable.PieChart_sliceColor, Color.RED));
            a.recycle();
        }
    }
}
```

### 25.10.3 自定义 `onMeasure()`

默认的 `onMeasure()` 会使 `wrap_content` 的视图填满其父容器。自定义视图应正确测量自身：

```java
@Override
protected void onMeasure(int widthMeasureSpec, int heightMeasureSpec) {
    int desiredWidth = 200;  // Intrinsic size in pixels
    int desiredHeight = 200;

    int width = resolveSize(desiredWidth, widthMeasureSpec);
    int height = resolveSize(desiredHeight, heightMeasureSpec);

    setMeasuredDimension(width, height);
}
```

`View.resolveSize()` 是一个辅助方法，返回：
- 对于 `EXACTLY`：规格尺寸。
- 对于 `AT_MOST`：期望尺寸与规格尺寸中的较小值。
- 对于 `UNSPECIFIED`：期望尺寸。

一个更详细的实现，处理所有三种模式：

```java
private int measureDimension(int desiredSize, int measureSpec) {
    int result;
    int specMode = MeasureSpec.getMode(measureSpec);
    int specSize = MeasureSpec.getSize(measureSpec);

    switch (specMode) {
        case MeasureSpec.EXACTLY:
            result = specSize;  // Parent says exactly this size
            break;
        case MeasureSpec.AT_MOST:
            result = Math.min(desiredSize, specSize);  // Up to this size
            break;
        case MeasureSpec.UNSPECIFIED:
        default:
            result = desiredSize;  // Whatever you want
            break;
    }
    return result;
}
```

### 25.10.4 自定义 `onDraw()`

`Canvas` 和 `Paint` 对象是核心绘图原语：

```java
@Override
protected void onDraw(Canvas canvas) {
    super.onDraw(canvas);

    int width = getWidth();
    int height = getHeight();
    int radius = Math.min(width, height) / 2;
    int cx = width / 2;
    int cy = height / 2;

    // Draw background circle
    mPaint.setColor(Color.LTGRAY);
    mPaint.setStyle(Paint.Style.FILL);
    canvas.drawCircle(cx, cy, radius, mPaint);

    // Draw pie slice
    mPaint.setColor(mSliceColor);
    mOvalBounds.set(cx - radius, cy - radius,
                    cx + radius, cy + radius);
    canvas.drawArc(mOvalBounds, -90, mSweepAngle, true, mPaint);

    // Draw text label
    mPaint.setColor(Color.BLACK);
    mPaint.setTextSize(48);
    mPaint.setTextAlign(Paint.Align.CENTER);
    canvas.drawText(mLabel, cx, cy, mPaint);
}
```

### 25.10.5 Canvas 绘图原语

| 方法 | 描述 |
|--------|-------------|
| `drawRect(left, top, right, bottom, paint)` | 绘制矩形 |
| `drawCircle(cx, cy, radius, paint)` | 绘制圆形 |
| `drawArc(oval, startAngle, sweepAngle, useCenter, paint)` | 绘制弧线 |
| `drawLine(startX, startY, stopX, stopY, paint)` | 绘制直线 |
| `drawPath(path, paint)` | 绘制任意路径 |
| `drawText(text, x, y, paint)` | 绘制文本 |
| `drawBitmap(bitmap, left, top, paint)` | 绘制位图 |
| `drawRoundRect(rect, rx, ry, paint)` | 绘制圆角矩形 |

### 25.10.6 Paint 配置

`Paint` 控制绘制操作如何渲染：

| 属性 | 效果 |
|----------|--------|
| `setColor(int)` | 填充/描边颜色 |
| `setStyle(Style)` | `FILL`、`STROKE` 或 `FILL_AND_STROKE` |
| `setStrokeWidth(float)` | 描边宽度（像素） |
| `setAntiAlias(boolean)` | 启用抗锯齿 |
| `setTextSize(float)` | 文本大小（像素） |
| `setTypeface(Typeface)` | 字体族 |
| `setShader(Shader)` | 渐变或位图着色器 |
| `setMaskFilter(MaskFilter)` | 模糊或浮雕滤镜 |
| `setPathEffect(PathEffect)` | 虚线、圆角等 |
| `setXfermode(Xfermode)` | Porter-Duff 合成模式 |
| `setShadowLayer(radius, dx, dy, color)` | 阴影 |

### 25.10.7 自定义视图中的 `invalidate()` 与 `requestLayout()`

这两种方法的选择对性能至关重要：

```mermaid
graph TB
    Change{"What changed?"}
    Change -->|"Only appearance<br/>(color, text, animation)"| INV["invalidate()"]
    Change -->|"Size or position<br/>(content length, visibility)"| RL["requestLayout()"]

    INV --> DrawOnly["Redraw only<br/>(fast)"]
    RL --> FullCycle["Measure + Layout + Draw<br/>(slower)"]
```

**最佳实践**：在自定义视图中，更新属性时：

```java
public void setSweepAngle(float angle) {
    if (mSweepAngle != angle) {
        mSweepAngle = angle;
        invalidate();  // Only visual change -- no size change
    }
}

public void setLabel(String label) {
    if (!Objects.equals(mLabel, label)) {
        mLabel = label;
        requestLayout();  // Text might change measured size
        invalidate();
    }
}
```

### 25.10.8 保存和恢复状态

自定义视图应在配置更改时保存其状态：

```java
@Override
protected Parcelable onSaveInstanceState() {
    Parcelable superState = super.onSaveInstanceState();
    Bundle bundle = new Bundle();
    bundle.putParcelable("super", superState);
    bundle.putFloat("sweepAngle", mSweepAngle);
    return bundle;
}

@Override
protected void onRestoreInstanceState(Parcelable state) {
    Bundle bundle = (Bundle) state;
    super.onRestoreInstanceState(bundle.getParcelable("super"));
    mSweepAngle = bundle.getFloat("sweepAngle");
    invalidate();
}
```

### 25.10.9 自定义 ViewGroup

创建自定义 `ViewGroup` 需要实现 `onLayout()` 来定位子视图：

```java
public class SimpleFlowLayout extends ViewGroup {

    @Override
    protected void onMeasure(int widthMeasureSpec, int heightMeasureSpec) {
        int maxWidth = MeasureSpec.getSize(widthMeasureSpec);
        int currentX = getPaddingLeft();
        int currentY = getPaddingTop();
        int lineHeight = 0;

        for (int i = 0; i < getChildCount(); i++) {
            View child = getChildAt(i);
            if (child.getVisibility() == GONE) continue;

            measureChild(child, widthMeasureSpec, heightMeasureSpec);
            int childWidth = child.getMeasuredWidth();
            int childHeight = child.getMeasuredHeight();

            if (currentX + childWidth > maxWidth - getPaddingRight()) {
                // Wrap to next line
                currentX = getPaddingLeft();
                currentY += lineHeight;
                lineHeight = 0;
            }

            currentX += childWidth;
            lineHeight = Math.max(lineHeight, childHeight);
        }

        int totalHeight = currentY + lineHeight + getPaddingBottom();
        setMeasuredDimension(
            resolveSize(maxWidth, widthMeasureSpec),
            resolveSize(totalHeight, heightMeasureSpec));
    }

    @Override
    protected void onLayout(boolean changed,
            int l, int t, int r, int b) {
        int maxWidth = r - l;
        int currentX = getPaddingLeft();
        int currentY = getPaddingTop();
        int lineHeight = 0;

        for (int i = 0; i < getChildCount(); i++) {
            View child = getChildAt(i);
            if (child.getVisibility() == GONE) continue;

            int childWidth = child.getMeasuredWidth();
            int childHeight = child.getMeasuredHeight();

            if (currentX + childWidth > maxWidth - getPaddingRight()) {
                currentX = getPaddingLeft();
                currentY += lineHeight;
                lineHeight = 0;
            }

            child.layout(currentX, currentY,
                         currentX + childWidth,
                         currentY + childHeight);
            currentX += childWidth;
            lineHeight = Math.max(lineHeight, childHeight);
        }
    }
}
```

### 25.10.10 自定义属性（`attrs.xml`）

自定义视图在 `res/values/attrs.xml` 中定义自己的 XML 属性：

```xml
<!-- res/values/attrs.xml -->
<declare-styleable name="PieChart">
    <attr name="sliceColor" format="color" />
    <attr name="showLabel" format="boolean" />
    <attr name="labelText" format="string" />
    <attr name="sliceAngle" format="float" />
    <attr name="animationDuration" format="integer" />
</declare-styleable>
```

在构造器中读取这些属性：

```java
private void init(Context context, AttributeSet attrs) {
    TypedArray a = context.obtainStyledAttributes(
        attrs, R.styleable.PieChart);
    try {
        mSliceColor = a.getColor(
            R.styleable.PieChart_sliceColor, Color.RED);
        mShowLabel = a.getBoolean(
            R.styleable.PieChart_showLabel, true);
        mLabelText = a.getString(
            R.styleable.PieChart_labelText);
        mSliceAngle = a.getFloat(
            R.styleable.PieChart_sliceAngle, 90f);
        mAnimDuration = a.getInteger(
            R.styleable.PieChart_animationDuration, 300);
    } finally {
        a.recycle();  // MUST recycle TypedArray
    }
}
```

在 XML 中使用：

```xml
<com.example.PieChart
    xmlns:app="http://schemas.android.com/apk/res-auto"
    android:layout_width="200dp"
    android:layout_height="200dp"
    app:sliceColor="#FF5722"
    app:showLabel="true"
    app:labelText="45%"
    app:sliceAngle="162" />
```

支持的属性格式：

| 格式 | 示例 | Java 类型 |
|--------|---------|-----------|
| `boolean` | `true` / `false` | `boolean` |
| `color` | `#FF0000` / `@color/red` | `int` (ARGB) |
| `dimension` | `16dp` / `24sp` | `float` (像素) |
| `float` | `0.5` | `float` |
| `fraction` | `50%` / `50%p` | `float` |
| `integer` | `42` | `int` |
| `string` | `"Hello"` | `String` |
| `reference` | `@drawable/icon` | 资源 ID (`int`) |
| `enum` | 已定义的值 | `int` |
| `flag` | 可组合的值 | `int` (位域) |

### 25.10.11 自定义视图中的触摸处理

需要处理触摸手势的自定义视图应使用 `GestureDetector` 或直接实现 `onTouchEvent()`：

```java
public class SwipeView extends View {
    private GestureDetectorCompat mDetector;
    private float mOffsetX = 0;

    public SwipeView(Context context, AttributeSet attrs) {
        super(context, attrs);
        mDetector = new GestureDetectorCompat(context,
            new GestureDetector.SimpleOnGestureListener() {
                @Override
                public boolean onScroll(MotionEvent e1, MotionEvent e2,
                        float distanceX, float distanceY) {
                    mOffsetX -= distanceX;
                    invalidate();
                    return true;
                }

                @Override
                public boolean onFling(MotionEvent e1, MotionEvent e2,
                        float velocityX, float velocityY) {
                    // Start fling animation
                    return true;
                }

                @Override
                public boolean onDown(MotionEvent e) {
                    return true;  // Must return true to receive events
                }
            });
    }

    @Override
    public boolean onTouchEvent(MotionEvent event) {
        return mDetector.onTouchEvent(event);
    }

    @Override
    protected void onDraw(Canvas canvas) {
        canvas.translate(mOffsetX, 0);
        // Draw content at offset position
    }
}
```

自定义触摸处理的关键规则：

1. **在 `GestureDetector` 的 `onDown()` 中返回 `true`**，或在 `onTouchEvent()` 的 `ACTION_DOWN` 中返回 `true`。返回 `false` 意味着视图不想要该手势的后续事件。

2. **当视图获取手势所有权时，调用 `parent.requestDisallowInterceptTouchEvent(true)`**，以防止父视图拦截。

3. **处理 `ACTION_CANCEL`**——始终重置手势状态。父视图可随时拦截，并向子视图发送 `CANCEL` 事件。

4. **使用 `VelocityTracker` 进行甩动检测**（如果不使用 `GestureDetector`）：

```java
VelocityTracker tracker = VelocityTracker.obtain();
tracker.addMovement(event);
if (event.getAction() == MotionEvent.ACTION_UP) {
    tracker.computeCurrentVelocity(1000);  // pixels per second
    float vx = tracker.getXVelocity();
    float vy = tracker.getYVelocity();
    tracker.recycle();
}
```

### 25.10.12 自定义 Drawable 与 Drawable-View 关系

视图可以有背景 `Drawable`、前景 `Drawable` 以及在 `onDraw()` 中绘制的任意数量自定义 drawable。`View` 与 `Drawable` 之间的关系是双向的：

```mermaid
graph LR
    View -->|"setBackground()"| Drawable
    Drawable -->|"setCallback(this)"| View
    Drawable -->|"invalidateSelf()"| View
    View -->|"invalidateDrawable()"| Redraw
```

当 `Drawable` 需要重绘时（例如动画帧），它会调用 `invalidateSelf()`，进而调用视图上的 `Drawable.Callback.invalidateDrawable()`。视图接着调用 `invalidate()` 触发重绘。

此回调机制很重要：如果你持有 `Drawable` 的引用但未将其回调设置为某个视图，则动画 drawable 将不会更新。反之，如果 drawable 的回调引用了已分离的视图，则可能导致视图泄露。

### 25.10.13 复合视图与自定义布局

创建复杂的自定义 UI 有两种方法：

**复合视图**——继承 `LinearLayout`（或类似布局），在构造器中填充 XML 布局，并暴露高级 API：

```java
public class UserCard extends LinearLayout {
    private ImageView mAvatar;
    private TextView mName;

    public UserCard(Context context, AttributeSet attrs) {
        super(context, attrs);
        inflate(context, R.layout.user_card, this);
        mAvatar = findViewById(R.id.avatar);
        mName = findViewById(R.id.name);
    }

    public void setUser(String name, Bitmap avatar) {
        mName.setText(name);
        mAvatar.setImageBitmap(avatar);
    }
}
```

**自定义布局**——继承 `ViewGroup` 并实现 `onMeasure()` / `onLayout()`，以完全控制子视图的定位（如上面 `SimpleFlowLayout` 示例所示）。

| 方面 | 复合视图 | 自定义布局 |
|--------|--------------|--------------|
| 复杂度 | 低 | 高 |
| 灵活性 | 受限于 XML 布局 | 完全控制 |
| 性能 | 额外的嵌套层级 | 最优 |
| 可复用性 | 良好 | 极佳 |
| 使用场景 | 简单组合 | 复杂排列 |

### 25.10.14 自定义视图性能最佳实践

1. **避免在 `onDraw()` 中分配对象**——在构造器或 `init()` 中预先创建 `Paint`、`Path`、`RectF` 对象。

2. **使用 `clipRect()` 限制绘制区域**——当只有视图的一部分区域失效时，画布裁剪矩形可限制需要渲染的区域。

3. **动画时使用硬件层**——动画期间设置 `setLayerType(LAYER_TYPE_HARDWARE, null)`，完成后设置 `LAYER_TYPE_NONE`。

4. **减少过度绘制**——避免堆叠不透明背景。使用 `canvas.clipRect()` 或 `RenderNode` 裁剪来防止在不透明兄弟视图下方绘制。

5. **使用 GPU 渲染分析器**——在开发者选项中启用「Profile GPU rendering」来识别慢帧。

6. **避免过深的层级**——每增加一层都会增加测量/布局成本。优先使用 `ConstraintLayout` 或扁平的自定义布局。

---
## 25.11 关键源文件快速参考

| 概念 | 主要文件 | 关键方法/类 |
|---------|-------------|-----------------|
| 视图测量 | `View.java:28787` | `measure()`, `onMeasure()` |
| 视图布局 | `View.java:26040` | `layout()`, `onLayout()` |
| 视图绘制 | `View.java:25493` | `draw()`, `onDraw()` |
| 测量规范（MeasureSpec） | `View.java:31989` | 内部类 `MeasureSpec` |
| 触摸分发（View） | `View.java:16932` | `dispatchTouchEvent()` |
| 触摸分发（ViewGroup） | `ViewGroup.java:2756` | `dispatchTouchEvent()` |
| 触摸拦截 | `ViewGroup.java:3421` | `onInterceptTouchEvent()` |
| 触摸处理 | `View.java:18447` | `onTouchEvent()` |
| 遍历编排 | `ViewRootImpl.java:3924` | `performTraversals(long)` |
| 调度遍历 | `ViewRootImpl.java:3307` | `scheduleTraversals()` |
| 测量入口 | `ViewRootImpl.java:5472` | `performMeasure()` |
| 布局入口 | `ViewRootImpl.java:5538` | `performLayout()` |
| 绘制入口 | `ViewRootImpl.java:6161` | `draw()` |
| 显示列表记录 | `View.java:24306` | `updateDisplayListIfDirty()` |
| 使无效（Invalidation） | `View.java:21431` | `invalidate()` |
| 布局请求 | `View.java:28723` | `requestLayout()` |
| 编舞者帧（Choreographer） | `Choreographer.java:1201` | `doCallbacks()` |
| 帧率请求 | `View.java:35127` | `setRequestedFrameRate()` |
| 窗口插入（Window Insets） | `WindowInsets.java:80` | `WindowInsets`、`Type` |
| 插入分发 | `View.java:13081` | `dispatchApplyWindowInsets()` |
| 无障碍功能 | `View.java:9564` | `createAccessibilityNodeInfo()` |
| 布局膨胀 | `LayoutInflater.java:509` | `inflate()` |
| 线程化渲染器（ThreadedRenderer） | `ThreadedRenderer.java:67` | `ThreadedRenderer` |
| 焦点搜索 | `FocusFinder.java:38` | `FocusFinder` |
| ViewRootImpl 设置 | `ViewRootImpl.java:1649` | `setView()` |

---
## 25.12 Android 17 视图系统更新

视图系统已相当成熟，因此 Android 17 的变更更多是渐进式的，而非结构性的。在 `frameworks/base` 中涉及视图、输入和 HWUI 代码的 16→17 差异中，有三个主要线程：更深入的「自适应刷新率（Adaptive Refresh Rate，ARR）」帧率处理、窗口插值动画同步成为默认行为，以及持续将 HWUI 渲染工作移出应用进程的投入。本部分将把这些内容融入上述机制中。

### 25.12.1 自适应刷新率与视图速度 API

第 25.4.9 节介绍了帧率投票机制。Android 17 将其构建为完整的「自适应刷新率（Adaptive Refresh Rate，ARR）」管道，允许工具包为每一帧选择合适的刷新率，而不是始终以面板的最高频率运行。相关代码均位于 `frameworks/base/core/java/android/view/View.java`：

- **`setRequestedFrameRate(float)`**（第 35127 行）——应用的显式投票，可以是正数 Hz 值，也可以是负数 `REQUESTED_FRAME_RATE_CATEGORY_*` 哨兵值（第 5958 行）。
- **`setFrameContentVelocity(float)`** / **`getFrameContentVelocity()`**（第 35083 行）——「视图速度（View Velocity）」API。滚动容器报告其内容移动的速度（像素/秒）；HWUI 和平台将该速度映射到帧率类别，因此快速滑动获得高刷新率，慢速漂移获得较低刷新率。

```
Source: frameworks/base/core/java/android/view/View.java (line 35083)

    @FlaggedApi(FLAG_VIEW_VELOCITY_API)
    public void setFrameContentVelocity(float pixelsPerSecond) { ... }
```

`ViewRootImpl` 将这些信号汇总为 `mPreferredFrameRateCategory`、`mPreferredFrameRate` 和一个 `mIsFrameRateBoosting` 标志（在 `frameworks/base/core/java/android/view/ViewRootImpl.java` 的第 1228 行附近声明），并在遍历期间将其解析为整数 `Surface.FRAME_RATE_CATEGORY_*` 值，然后报告给 SurfaceFlinger。这也是为什么 `performTraversals()` 和 `doTraversal()` 现在携带 VSYNC `frameTimeNanos`（第 25.2.10 节和第 25.4.4 节）：帧时间将速度到频率的映射锁定到单个一致的帧。

每帧决策的流程如下：

```mermaid
graph TD
    Vote["View votes:<br/>setRequestedFrameRate() /<br/>setFrameContentVelocity()"] --> Agg["ViewRootImpl aggregates<br/>(mPreferredFrameRateCategory,<br/>mPreferredFrameRate)"]
    Agg --> Resolve["Resolve to Surface<br/>FRAME_RATE_CATEGORY_* (1-5)"]
    Resolve --> SF["Report to SurfaceFlinger<br/>during traversal"]
    SF --> Panel["Display driver picks<br/>refresh rate"]
```

在「多刷新率（Multiple-Refresh-Rate，MRR）」面板上，平台跳过 `setFrameRateCategory` 调用（通过 `hasArrSupport` 检查进行门控），因此相同的工具包代码在无法改变刷新率的硬件上不起作用。

### 25.12.2 同步窗口插值动画

插值动画回调 API（第 25.6.6 节）描述了当 IME 或系统栏滑入和滑出时视图如何插值其布局。在 Android 17 中，平台新增了「同步插值动画（synchronized insets animation）」：系统窗口的几何形状和应用动画帧同步推进，因此 IME 及其推开的内容在过渡期间保持视觉锁定，而不是漂移分开。

该默认开启的行为通过 `usesSyncedInsetsAnimationByDefault()` 暴露给插值控制器宿主：

```
Source: frameworks/base/core/java/android/view/InsetsController.java (line 244)

    /**
     * @return {@code true} if the default synchronized insets animation is
     *         enabled for this host, {@code false} otherwise.
     */
    default boolean usesSyncedInsetsAnimationByDefault() {
        return false;
    }
```

由于完全同步的动画依赖于渲染管线的跟上，该功能在无高端图形设备的设备上被禁用，并且对于驱动自身插值动画且不希望使用同步路径的应用，提供了活动级别的退出选项。从应用的角度来看，第 25.6.6 节中的 `WindowInsetsAnimation.Callback` 契约未变——同步发生在回调之下，在 `InsetsController` 和 `ViewRootImpl` 内部。

### 25.12.3 HWUI：将渲染移出应用进程

第 25.5 节描述了 HWUI 在应用进程内的 UI 线程/渲染线程分离。Android 17 延续了一项长期努力，将部分工作完全移出应用进程——即远程渲染某些 `RenderNode` 层（在 SurfaceFlinger 中），而不是在应用自己的渲染线程上进行。目标是实现更好的隔离性，并能够合成应用记录的显示列表，而无需将每个层都通过应用进行往返。

这项工作被搁置在 `frameworks/base/libs/hwui/aconfig/hwui_flags.aconfig` 中的 HWUI aconfig 标志之后，并涉及 `CanvasContext` / 渲染管线抽象（例如，允许在没有 `Surface` 的情况下绘图，并通过管道向 HWUI 传递单独的渲染尺寸）。对应用开发者而言，表面层保持不变：你仍然使用 `RecordingCanvas` 将显示列表记录到 `RenderNode`（第 25.5.3 节），并且 `ThreadedRenderer` 仍然驱动 `syncAndDrawFrame()`。GPU 工作最终在何处执行正成为一个平台可以在不更改记录 API 的情况下重新定位的实现细节。

本版本中一个较小但可见的 HWUI 更改是，`ViewRootImpl` 通过 HWUI 抽象了圆角半径回调，而不是直接计算，从而使 `RoundedCorners` / `DisplayShape` 数据（第 25.6.7 节）与渲染管线实际裁剪的内容保持一致。

### 25.12.4 未变化的内容

明确指出连续性是有必要的，因为基本原理跨版本保持不变。测量-布局-绘制契约（第 25.2 节）、`MeasureSpec` 位打包、`ViewGroup.dispatchTouchEvent()` 算法（第 25.3.6 节）、`InputStage` 管道（第 25.4.7 节）、`RenderNode` 显示列表模型（第 25.5 节）以及类型化的 `WindowInsets.Type` 标志（第 25.6.2 节）在 Android 17 中均未改变。上述差异是建立在该稳定核心之上的细化，这就是为什么本章的大部分内容在多个版本中仍保持准确。

---
## 25.13 动手实践：亲身体验实验

### 实验 25.1：追踪测量-布局-绘制周期

创建一个自定义 `View` 来记录每个生命周期回调：

```java
public class TracingView extends View {
    private static final String TAG = "TracingView";

    public TracingView(Context context, AttributeSet attrs) {
        super(context, attrs);
    }

    @Override
    protected void onMeasure(int widthMeasureSpec, int heightMeasureSpec) {
        Log.d(TAG, "onMeasure: width=" +
            MeasureSpec.toString(widthMeasureSpec) +
            " height=" + MeasureSpec.toString(heightMeasureSpec));
        super.onMeasure(widthMeasureSpec, heightMeasureSpec);
        Log.d(TAG, "  -> measured: " + getMeasuredWidth()
            + "x" + getMeasuredHeight());
    }

    @Override
    protected void onLayout(boolean changed,
            int left, int top, int right, int bottom) {
        Log.d(TAG, "onLayout: changed=" + changed +
            " l=" + left + " t=" + top +
            " r=" + right + " b=" + bottom);
    }

    @Override
    protected void onDraw(Canvas canvas) {
        Log.d(TAG, "onDraw: canvas=" + canvas.getWidth()
            + "x" + canvas.getHeight());
        canvas.drawColor(Color.CYAN);
    }
}
```

**预期的 logcat 输出**（首次显示时）：
```
D/TracingView: onMeasure: width=EXACTLY 1080 height=AT_MOST 1920
D/TracingView:   -> measured: 1080x1920
D/TracingView: onLayout: changed=true l=0 t=0 r=1080 b=1920
D/TracingView: onDraw: canvas=1080x1920
```

**练习**：将该视图添加到 `ScrollView` 中，并观察高度的测量规格模式如何变为 `UNSPECIFIED`。

---

### 实验 25.2：观察触摸事件分发

创建一个包含嵌套 `ViewGroup` 拦截器的布局：

```java
public class LoggingLinearLayout extends LinearLayout {
    private final String mName;

    public LoggingLinearLayout(Context context, String name) {
        super(context);
        mName = name;
    }

    @Override
    public boolean dispatchTouchEvent(MotionEvent ev) {
        Log.d("Touch", mName + ".dispatchTouchEvent: "
            + MotionEvent.actionToString(ev.getAction()));
        return super.dispatchTouchEvent(ev);
    }

    @Override
    public boolean onInterceptTouchEvent(MotionEvent ev) {
        Log.d("Touch", mName + ".onInterceptTouchEvent: "
            + MotionEvent.actionToString(ev.getAction()));
        return false;  // Change to true to see interception
    }

    @Override
    public boolean onTouchEvent(MotionEvent ev) {
        Log.d("Touch", mName + ".onTouchEvent: "
            + MotionEvent.actionToString(ev.getAction()));
        return false;
    }
}
```

构建层级结构：Outer -> Inner -> Button。观察分发顺序：

```
D/Touch: Outer.dispatchTouchEvent: ACTION_DOWN
D/Touch: Outer.onInterceptTouchEvent: ACTION_DOWN
D/Touch: Inner.dispatchTouchEvent: ACTION_DOWN
D/Touch: Inner.onInterceptTouchEvent: ACTION_DOWN
D/Touch: [Button handles ACTION_DOWN]
D/Touch: Outer.dispatchTouchEvent: ACTION_UP
D/Touch: Outer.onInterceptTouchEvent: ACTION_UP
D/Touch: Inner.dispatchTouchEvent: ACTION_UP
D/Touch: Inner.onInterceptTouchEvent: ACTION_UP
D/Touch: [Button handles ACTION_UP -> onClick]
```

**练习**：让 Outer 的 `onInterceptTouchEvent()` 在 `ACTION_MOVE` 时返回 `true`，并观察子视图如何接收到 `ACTION_CANCEL`。

---

### 实验 25.3：可视化硬件加速

比较复杂路径的软件渲染和硬件渲染：

```java
public class PerformanceTestView extends View {
    private Path mComplexPath;
    private Paint mPaint;
    private long mLastDrawTimeNs;

    @Override
    protected void onDraw(Canvas canvas) {
        long start = System.nanoTime();

        // Draw 1000 circles
        for (int i = 0; i < 1000; i++) {
            float x = (float)(Math.random() * getWidth());
            float y = (float)(Math.random() * getHeight());
            mPaint.setColor(Color.argb(128,
                (int)(Math.random() * 255),
                (int)(Math.random() * 255),
                (int)(Math.random() * 255)));
            canvas.drawCircle(x, y, 20, mPaint);
        }

        mLastDrawTimeNs = System.nanoTime() - start;
        Log.d("Perf", "Draw time: " +
            (mLastDrawTimeNs / 1_000_000.0) + " ms" +
            " hardware=" + canvas.isHardwareAccelerated());
    }
}
```

**练习**：在 `LAYER_TYPE_NONE`、`LAYER_TYPE_SOFTWARE` 和 `LAYER_TYPE_HARDWARE` 之间切换图层类型，并比较帧时间。使用 `adb shell dumpsys gfxinfo <package>` 查看帧统计信息。

---

### 实验 25.4：边距处理

构建一个边缘到边缘（edge-to-edge）的 Activity 并处理边距：

```java
public class InsetsActivity extends Activity {
    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        // Go edge-to-edge
        getWindow().setDecorFitsSystemWindows(false);

        View root = new View(this);
        root.setBackgroundColor(Color.WHITE);
        setContentView(root);

        root.setOnApplyWindowInsetsListener((v, insets) -> {
            Insets systemBars = insets.getInsets(
                WindowInsets.Type.systemBars());
            Insets ime = insets.getInsets(WindowInsets.Type.ime());
            Insets cutout = insets.getInsets(
                WindowInsets.Type.displayCutout());

            Log.d("Insets", "System bars: " + systemBars);
            Log.d("Insets", "IME: " + ime);
            Log.d("Insets", "Cutout: " + cutout);

            v.setPadding(
                Math.max(systemBars.left, cutout.left),
                Math.max(systemBars.top, cutout.top),
                Math.max(systemBars.right, cutout.right),
                Math.max(systemBars.bottom, Math.max(ime.bottom,
                         cutout.bottom)));

            return WindowInsets.CONSUMED;
        });
    }
}
```

**练习**：显示软键盘并观察 IME 边距如何变化。尝试使用 `WindowInsetsAnimation.Callback` 响应式地动画化内容。

---

### 实验 25.5：使用 Systrace 进行焦点导航

测试方向性焦点导航：

```xml
<LinearLayout
    android:orientation="vertical"
    android:keyboardNavigationCluster="true">

    <Button android:id="@+id/btn1"
        android:text="Button 1"
        android:nextFocusDown="@+id/btn3" />

    <Button android:id="@+id/btn2"
        android:text="Button 2" />

    <Button android:id="@+id/btn3"
        android:text="Button 3"
        android:focusedByDefault="true" />
</LinearLayout>
```

**练习**：连接物理键盘或使用 `adb shell input keyevent` 发送 `KEYCODE_DPAD_DOWN` (20) 和 `KEYCODE_TAB` (61)。通过 logcat 观察焦点移动。使用 `adb shell dumpsys activity <package>` 检查当前焦点状态。

---

### 实验 25.6：构建自定义 AnalogClock 视图

将所有概念整合到一个自定义模拟时钟中：

```java
public class AnalogClockView extends View {
    private Paint mHourPaint, mMinutePaint, mSecondPaint, mTickPaint;
    private float mHour, mMinute, mSecond;
    private Handler mHandler = new Handler(Looper.getMainLooper());

    private Runnable mTickRunnable = new Runnable() {
        @Override
        public void run() {
            Calendar cal = Calendar.getInstance();
            mHour = cal.get(Calendar.HOUR_OF_DAY) % 12
                  + cal.get(Calendar.MINUTE) / 60f;
            mMinute = cal.get(Calendar.MINUTE)
                    + cal.get(Calendar.SECOND) / 60f;
            mSecond = cal.get(Calendar.SECOND)
                    + cal.get(Calendar.MILLISECOND) / 1000f;
            invalidate();  // Only visual change
            mHandler.postDelayed(this, 16);  // ~60fps
        }
    };

    public AnalogClockView(Context context, AttributeSet attrs) {
        super(context, attrs);
        initPaints();
    }

    private void initPaints() {
        mHourPaint = new Paint(Paint.ANTI_ALIAS_FLAG);
        mHourPaint.setStrokeWidth(8);
        mHourPaint.setStrokeCap(Paint.Cap.ROUND);

        mMinutePaint = new Paint(Paint.ANTI_ALIAS_FLAG);
        mMinutePaint.setStrokeWidth(4);
        mMinutePaint.setStrokeCap(Paint.Cap.ROUND);

        mSecondPaint = new Paint(Paint.ANTI_ALIAS_FLAG);
        mSecondPaint.setColor(Color.RED);
        mSecondPaint.setStrokeWidth(2);

        mTickPaint = new Paint(Paint.ANTI_ALIAS_FLAG);
        mTickPaint.setStrokeWidth(2);
    }

    @Override
    protected void onMeasure(int widthMeasureSpec, int heightMeasureSpec) {
        int desired = 400;
        int width = resolveSize(desired, widthMeasureSpec);
        int height = resolveSize(desired, heightMeasureSpec);
        int size = Math.min(width, height);
        setMeasuredDimension(size, size);
    }

    @Override
    protected void onDraw(Canvas canvas) {
        int cx = getWidth() / 2;
        int cy = getHeight() / 2;
        int radius = Math.min(cx, cy) - 10;

        // Draw tick marks
        for (int i = 0; i < 12; i++) {
            float angle = (float)(i * Math.PI / 6);
            float startR = radius * 0.85f;
            float endR = radius * 0.95f;
            canvas.drawLine(
                cx + startR * (float)Math.sin(angle),
                cy - startR * (float)Math.cos(angle),
                cx + endR * (float)Math.sin(angle),
                cy - endR * (float)Math.cos(angle),
                mTickPaint);
        }

        // Draw hour hand
        float hourAngle = (float)(mHour * Math.PI / 6);
        canvas.drawLine(cx, cy,
            cx + radius * 0.5f * (float)Math.sin(hourAngle),
            cy - radius * 0.5f * (float)Math.cos(hourAngle),
            mHourPaint);

        // Draw minute hand
        float minuteAngle = (float)(mMinute * Math.PI / 30);
        canvas.drawLine(cx, cy,
            cx + radius * 0.7f * (float)Math.sin(minuteAngle),
            cy - radius * 0.7f * (float)Math.cos(minuteAngle),
            mMinutePaint);

        // Draw second hand
        float secondAngle = (float)(mSecond * Math.PI / 30);
        canvas.drawLine(cx, cy,
            cx + radius * 0.8f * (float)Math.sin(secondAngle),
            cy - radius * 0.8f * (float)Math.cos(secondAngle),
            mSecondPaint);
    }

    @Override
    protected void onAttachedToWindow() {
        super.onAttachedToWindow();
        mHandler.post(mTickRunnable);
    }

    @Override
    protected void onDetachedFromWindow() {
        super.onDetachedFromWindow();
        mHandler.removeCallbacks(mTickRunnable);
    }

    // Accessibility: announce time
    @Override
    public void onInitializeAccessibilityNodeInfo(
            AccessibilityNodeInfo info) {
        super.onInitializeAccessibilityNodeInfo(info);
        info.setContentDescription(
            String.format("%d:%02d", (int)mHour, (int)mMinute));
    }
}
```

**练习**：

1. 添加 `onSaveInstanceState()` / `onRestoreInstanceState()` 以在屏幕旋转时保留显示模式（模拟/数字）。

2. 添加自定义 XML 属性（`app:hourHandColor`、`app:showSeconds`）并通过 `TypedArray` 在构造函数中读取它们。

3. 让视图通过 `ACCESSIBILITY_LIVE_REGION_POLITE` 播报时间变化，以便 TalkBack 定期读取时间。

4. 使用 `Choreographer.postFrameCallback()` 替代 `Handler.postDelayed()`，以实现与 VSYNC 同步的更平滑动画。

5. 使用 `adb shell dumpsys gfxinfo <package> framestats` 分析视图，并判断是否有任何帧超过 16ms 预算。

---

### 实验 25.7：Systrace / Perfetto 分析

在滚动 `RecyclerView` 时记录一次 Perfetto trace：

```bash
# Record a 5-second trace with view-related categories
adb shell perfetto -o /data/misc/perfetto-traces/view_trace.perfetto-trace \
    -t 5s \
    --txt <<EOF
buffers: { size_kb: 65536 }
data_sources: {
    config {
        name: "linux.ftrace"
        ftrace_config {
            ftrace_events: "sched/sched_switch"
            ftrace_events: "power/suspend_resume"
            atrace_categories: "view"
            atrace_categories: "gfx"
            atrace_categories: "input"
            atrace_apps: "com.example.app"
        }
    }
}
EOF
```

在 `ui.perfetto.dev` 中打开 trace，并查找：

1. UI 线程上的 **measure** / **layout** / **draw** 片段。
2. RenderThread 上的 **DrawFrame** 片段。
3. 显示输入到显示延迟的 **deliverInputEvent**。
4. 显示帧回调执行顺序的 **Choreographer#doFrame**。

**练习**：在 `onBindViewHolder()` 中故意插入 20ms 的睡眠，并在 trace 中观察卡顿。然后将耗时操作移至后台线程，并验证卡顿消失。

---

### 实验 25.8：LayoutInflater Factory

拦截视图创建，将所有的 `Button` 实例替换为自定义样式的按钮：

```java
LayoutInflater inflater = getLayoutInflater();
inflater.setFactory2(new LayoutInflater.Factory2() {
    @Override
    public View onCreateView(View parent, String name,
            Context context, AttributeSet attrs) {
        if ("Button".equals(name)) {
            Log.d("Factory", "Intercepting Button creation");
            Button button = new Button(context, attrs);
            button.setAllCaps(false);
            button.setBackgroundColor(Color.MAGENTA);
            return button;
        }
        return null;  // Fall through to default
    }

    @Override
    public View onCreateView(String name, Context context,
            AttributeSet attrs) {
        return null;
    }
});
```

**练习**：检查 `AppCompatActivity` 如何使用 `Factory2` 将 `Button` 替换为 `AppCompatButton`，将 `TextView` 替换为 `AppCompatTextView` 等。阅读 AndroidX 源码中的 `AppCompatViewInflater.java`。

---

### 实验 25.9：测量视图层级的性能

比较不同布局策略的性能：

```java
public class MeasureBenchmark {
    // Strategy 1: Deep nested LinearLayouts
    private View createDeepHierarchy(Context ctx, int depth) {
        if (depth == 0) {
            TextView tv = new TextView(ctx);
            tv.setText("Leaf");
            return tv;
        }
        LinearLayout ll = new LinearLayout(ctx);
        ll.setOrientation(LinearLayout.VERTICAL);
        ll.addView(createDeepHierarchy(ctx, depth - 1));
        return ll;
    }

    // Strategy 2: Flat ConstraintLayout
    private View createFlatHierarchy(Context ctx, int count) {
        ConstraintLayout cl = new ConstraintLayout(ctx);
        for (int i = 0; i < count; i++) {
            TextView tv = new TextView(ctx);
            tv.setId(View.generateViewId());
            tv.setText("Item " + i);
            cl.addView(tv);
        }
        return cl;
    }

    public void benchmark(Context ctx) {
        // Measure a depth-20 hierarchy
        View deep = createDeepHierarchy(ctx, 20);
        long start = System.nanoTime();
        int wSpec = View.MeasureSpec.makeMeasureSpec(1080,
            View.MeasureSpec.EXACTLY);
        int hSpec = View.MeasureSpec.makeMeasureSpec(1920,
            View.MeasureSpec.EXACTLY);
        deep.measure(wSpec, hSpec);
        long deepTime = System.nanoTime() - start;

        // Measure a flat 20-child hierarchy
        View flat = createFlatHierarchy(ctx, 20);
        start = System.nanoTime();
        flat.measure(wSpec, hSpec);
        long flatTime = System.nanoTime() - start;

        Log.d("Benchmark", "Deep (20 levels): "
            + (deepTime / 1000) + " us");
        Log.d("Benchmark", "Flat (20 children): "
            + (flatTime / 1000) + " us");
    }
}
```

**练习**：运行此基准测试并比较结果。然后将深度/数量增加至 50 和 100。将结果绘制成图表，观察扁平层级如何线性扩展测量时间，而嵌套层级（尤其是当每一层都使用 `wrap_content` 时）则可能呈指数级增长。

---

### 实验 25.10：使用开发者选项调试绘制

Android 提供了多个用于调试视图系统的开发者选项：

1. **显示布局边界**（`设置 > 开发者选项 > 显示布局边界`）：为每个视图绘制洋红色裁剪边界、蓝色外边距和绿色内边距。

2. **GPU 渲染分析**（`开发者选项 > GPU 渲染分析`）：显示叠加的柱状图，每帧时间分解为：
   - **蓝色**：绘制（录制显示列表）
   - **绿色**：同步和上传（将显示列表同步到渲染线程）
   - **红色**：执行（GPU 执行）
   - **橙色**：处理（交换缓冲区）

3. **调试 GPU 过度绘制**（`开发者选项 > 调试 GPU 过度绘制`）：根据像素的绘制次数着色：
   - **无色**：绘制一次（最优）
   - **蓝色**：绘制两次（可接受）
   - **绿色**：绘制三次（需关注）
   - **粉色**：绘制四次（有问题）
   - **红色**：绘制五次以上（严重）

```bash
# Enable layout bounds programmatically (for debugging)
adb shell setprop debug.layout true
adb shell service call activity 1599295570

# Capture a GPU rendering dump
adb shell dumpsys gfxinfo com.example.app framestats

# Enable overdraw debugging
adb shell setprop debug.hwui.overdraw show
```

**练习**：运行一个具有复杂布局的应用，识别过度绘制热点。通过以下方式修复：

- 移除不必要的背景。
- 在自定义视图中使用 `canvas.clipRect()`。
- 在继承不期望背景的视图上设置 `android:background="@null"`。

---

### 实验 25.11：实现基于 VelocityTracker 的快速滑动

构建一个视图，追踪手指速度并执行快速滑动动画：

```java
public class FlingView extends View {
    private float mPosX, mPosY;
    private VelocityTracker mVelocityTracker;
    private Scroller mScroller;
    private float mLastTouchX, mLastTouchY;

    public FlingView(Context context, AttributeSet attrs) {
        super(context, attrs);
        mScroller = new Scroller(context);
    }

    @Override
    public boolean onTouchEvent(MotionEvent event) {
        switch (event.getActionMasked()) {
            case MotionEvent.ACTION_DOWN:
                if (!mScroller.isFinished()) {
                    mScroller.abortAnimation();
                }
                if (mVelocityTracker == null) {
                    mVelocityTracker = VelocityTracker.obtain();
                } else {
                    mVelocityTracker.clear();
                }
                mVelocityTracker.addMovement(event);
                mLastTouchX = event.getX();
                mLastTouchY = event.getY();
                return true;

            case MotionEvent.ACTION_MOVE:
                mVelocityTracker.addMovement(event);
                float dx = event.getX() - mLastTouchX;
                float dy = event.getY() - mLastTouchY;
                mPosX += dx;
                mPosY += dy;
                mLastTouchX = event.getX();
                mLastTouchY = event.getY();
                invalidate();
                return true;

            case MotionEvent.ACTION_UP:
                mVelocityTracker.addMovement(event);
                mVelocityTracker.computeCurrentVelocity(1000);
                float vx = mVelocityTracker.getXVelocity();
                float vy = mVelocityTracker.getYVelocity();

                ViewConfiguration vc =
                    ViewConfiguration.get(getContext());
                if (Math.abs(vx) > vc.getScaledMinimumFlingVelocity()
                        || Math.abs(vy)
                            > vc.getScaledMinimumFlingVelocity()) {
                    mScroller.fling(
                        (int)mPosX, (int)mPosY,
                        (int)vx, (int)vy,
                        Integer.MIN_VALUE, Integer.MAX_VALUE,
                        Integer.MIN_VALUE, Integer.MAX_VALUE);
                    invalidate();
                }
                mVelocityTracker.recycle();
                mVelocityTracker = null;
                return true;

            case MotionEvent.ACTION_CANCEL:
                if (mVelocityTracker != null) {
                    mVelocityTracker.recycle();
                    mVelocityTracker = null;
                }
                return true;
        }
        return false;
    }

    @Override
    public void computeScroll() {
        if (mScroller.computeScrollOffset()) {
            mPosX = mScroller.getCurrX();
            mPosY = mScroller.getCurrY();
            invalidate();
        }
    }

    @Override
    protected void onDraw(Canvas canvas) {
        canvas.drawColor(Color.WHITE);
        Paint p = new Paint(Paint.ANTI_ALIAS_FLAG);
        p.setColor(Color.BLUE);
        canvas.drawCircle(mPosX + getWidth() / 2f,
                          mPosY + getHeight() / 2f, 50, p);
    }
}
```

**练习**：

1. 使用 `OverScroller` 替代 `Scroller` 并通过 `setFriction()` 设置摩擦系数，从而增加摩擦力。

2. 添加边界约束，使圆形在视图边缘反弹。

3. 记录速度值并与 `getScaledMinimumFlingVelocity()` 和 `getScaledMaximumFlingVelocity()` 进行比较。

4. 在 `computeScroll()` 中使用 `postInvalidateOnAnimation()` 替代 `invalidate()` 以实现 VSYNC 同步的更新。

---

### 实验 25.12：ViewOverlay 用于临时效果

`ViewOverlay` 允许在视图上方绘制，而不修改视图层级。这对于临时视觉效果非常有用：

```java
// Add a red circle overlay
Drawable circle = new ShapeDrawable(new OvalShape());
((ShapeDrawable) circle).getPaint().setColor(Color.RED);
circle.setBounds(100, 100, 200, 200);
view.getOverlay().add(circle);

// Animate and remove
ObjectAnimator fade = ObjectAnimator.ofInt(
    circle, "alpha", 255, 0);
fade.setDuration(1000);
fade.addListener(new AnimatorListenerAdapter() {
    @Override
    public void onAnimationEnd(Animator animation) {
        view.getOverlay().remove(circle);
    }
});
fade.start();
```

`ViewGroupOverlay` 扩展了 `ViewOverlay`，支持添加整个 `View` 对象。框架内部使用它来实现共享元素过渡——在动画期间，过渡视图会被重新父级化到窗口 `DecorView` 的覆盖层（overlay）。

**练习**：使用 `ViewGroupOverlay` 在两个不同的父 `ViewGroup` 对象之间动画化一个 `View`，而无需进行重新父级化。

---

### 实验 25.13：窗口边距动画

实现一个同步的键盘动画：

```java
public class InsetsAnimActivity extends Activity {
    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        getWindow().setDecorFitsSystemWindows(false);

        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);

        EditText editText = new EditText(this);
        editText.setHint("Type here...");

        View spacer = new View(this);
        spacer.setLayoutParams(new LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT, 0, 1f));

        root.addView(spacer);
        root.addView(editText);
        setContentView(root);

        // Animate content with keyboard
        root.setWindowInsetsAnimationCallback(
            new WindowInsetsAnimation.Callback(
                WindowInsetsAnimation.Callback
                    .DISPATCH_MODE_CONTINUE_ON_SUBTREE) {

                private int mStartBottom;
                private int mEndBottom;

                @Override
                public void onPrepare(
                        @NonNull WindowInsetsAnimation animation) {
                    mStartBottom = root.getPaddingBottom();
                }

                @NonNull
                @Override
                public WindowInsetsAnimation.Bounds onStart(
                        @NonNull WindowInsetsAnimation animation,
                        @NonNull WindowInsetsAnimation.Bounds bounds) {
                    mEndBottom = root.getRootWindowInsets()
                        .getInsets(WindowInsets.Type.ime()).bottom;
                    return bounds;
                }

                @NonNull
                @Override
                public WindowInsets onProgress(
                        @NonNull WindowInsets insets,
                        @NonNull List<WindowInsetsAnimation>
                            runningAnimations) {
                    WindowInsetsAnimation imeAnim = null;
                    for (WindowInsetsAnimation anim
                            : runningAnimations) {
                        if ((anim.getTypeMask()
                                & WindowInsets.Type.ime()) != 0) {
                            imeAnim = anim;
                            break;
                        }
                    }
                    if (imeAnim != null) {
                        float fraction =
                            imeAnim.getInterpolatedFraction();
                        int bottom = (int)(mStartBottom
                            + (mEndBottom - mStartBottom) * fraction);
                        root.setPadding(0, 0, 0, bottom);
                    }
                    return insets;
                }

                @Override
                public void onEnd(
                        @NonNull WindowInsetsAnimation animation) {
                    // Final state applied
                }
            });
    }
}
```

**练习**：修改动画，同时也使用 `setTranslationY()` 将 `EditText` 向上平移，以实现键盘出现时的视差效果。
## 总结

本章对 Android 视图系统（View System）进行了全面的源码级讲解，涵盖了以下内容：

- **视图层级（View Hierarchy）**（第 25.1 节）：构成每个 Android UI 基础的 `View` / `ViewGroup` / `ViewRootImpl` 三件套。
- **测量-布局-绘制（Measure-Layout-Draw）**（第 25.2 节）：由 `performTraversals()` 驱动的三阶段渲染管线，以 `MeasureSpec` 作为约束协议，`requestLayout()` / `invalidate()` 作为触发机制。
- **触摸事件分发（Touch Dispatch）**（第 25.3 节）：`dispatchTouchEvent()` / `onInterceptTouchEvent()` / `onTouchEvent()` 链，通过层级路由触摸事件，支持多点触控拆分和嵌套滚动（nested scrolling）。
- **ViewRootImpl**（第 25.4 节）：通往 `WindowManagerService` 的桥接，管理 `Choreographer` 集成、同步屏障（sync barriers）、窗口重布局以及整个帧生命周期。
- **硬件加速（Hardware Acceleration）**（第 25.5 节）：`RenderNode` 显示列表（display lists）、`ThreadedRenderer`、UI 线程 / 渲染线程（Render Thread）分离，以及属性动画为何快速。
- **窗口内嵌（Window Insets）**（第 25.6 节）：带有类型化内嵌类别（typed inset categories）、显示切口（display cutouts）、圆角（rounded corners）和内嵌动画（inset animations）的现代内嵌 API。
- **焦点导航（Focus Navigation）**（第 25.7 节）：触摸模式（Touch mode）与非触摸模式、`FocusFinder` 空间算法、键盘集群（keyboard clusters）和焦点策略（focus strategies）。
- **无障碍（Accessibility）**（第 25.8 节）：`AccessibilityNodeInfo` 树生成、虚拟节点提供者（virtual node providers）、操作（actions）、事件（events）和内容描述（content descriptions）。
- **LayoutInflater**（第 25.9 节）：XML 解析、`Factory` / `Factory2` 钩子、通过反射缓存（reflection caching）构建视图，以及特殊标签（special tags）。
- **自定义视图（Custom Views）**（第 25.10 节）：完整的自定义视图契约（custom view contract）、`Canvas` / `Paint` 基本元素、性能最佳实践，以及自定义 `ViewGroup` 布局。
- **Android 17 更新**（第 25.12 节）：扩展的自适应刷新率（Adaptive Refresh Rate）管道和视图速度 API（View Velocity API）、默认同步的窗口内嵌动画，以及 HWUI 向进程外渲染（out-of-process rendering）的演进——所有这些都是在原本稳定的核心之上的优化。

视图系统是每一行应用程序 UI 代码最终执行的地方。理解其内部机制——从 `MeasureSpec` 的位打包（bit packing）到 `Choreographer` 的 VSYNC 同步，再到 `RenderNode` 的显示列表记录——对于构建高性能 Android 应用以及诊断复杂 UI 中出现微妙的布局和渲染问题至关重要。

---