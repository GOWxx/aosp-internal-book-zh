# 第14章：动画系统

Android 的动画系统经历了四代 API 的演进，每一代都致力于解决更广泛的运动类别 -- 从简单的视图层级变换，到基于物理的弹簧模型，再到协调的窗口管理器 Shell 转场。本章追踪一个动画值从应用代码到合成器（compositor）的完整路径，详细剖析了每个主要子系统，并展示了这些部分如何通过 Choreographer（编排器）的 VSYNC 驱动的时序脉冲连接在一起。
## 14.1 动画架构概述

### 14.1.1 四代动画

Android 提供了四个独立的动画层，每一层都建立在前一层之上：

| 代 | API 级别 | 包 / 位置 | 作用范围 |
|---|---|---|---|
| 视图动画（View Animation，旧版） | 1 | `android.view.animation` | 单个 View 上的矩阵（Matrix）+ 透明度（alpha） |
| 属性动画（Property Animation） | 11 | `android.animation` | 任意对象上的任意类型属性 |
| 过渡框架（Transition Framework） | 19 | `android.transition` | 跨 ViewGroup 的场景变更编排 |
| 外壳过渡（Shell Transitions） | 12L+ | `com.android.wm.shell.transition` | 跨窗口、跨任务的 WM 过渡 |

此外，平台还为基于物理的运动（`DynamicAnimation`、`SpringAnimation`、`FlingAnimation`）、原生 RenderThread 动画（HWUI）以及可绘制对象级别的动画（`AnimatedVectorDrawable`）提供了专门的子系统。

### 14.1.2 端到端动画数据流

```mermaid
graph TD
    subgraph "Application Process"
        A[App Code: animator.start] --> B[AnimationHandler]
        B --> C[Choreographer CALLBACK_ANIMATION]
        C --> D[ValueAnimator.doAnimationFrame]
        D --> E[PropertyValuesHolder.setAnimatedValue]
        E --> F[View.setTranslationX / setAlpha / ...]
        F --> G[RenderNode property update]
    end

    subgraph "RenderThread"
        G --> H[HWUI AnimatorManager.pushStaging]
        H --> I[BaseRenderNodeAnimator.animate]
        I --> J[RenderNode draw ops]
        J --> K[SurfaceFlinger composition]
    end

    subgraph "System Server WM"
        L[Transition request] --> M[TransitionController]
        M --> N[SurfaceAnimator creates leash]
        N --> O[SurfaceAnimationRunner]
        O --> P[ValueAnimator on AnimationThread]
        P --> Q[SurfaceControl.Transaction]
        Q --> K
    end

    subgraph "Shell Process"
        R[Transitions.java onTransitionReady] --> S[TransitionHandler.startAnimation]
        S --> T[DefaultTransitionHandler]
        T --> U[Animation on SurfaceControl]
        U --> K
    end
```

### 14.1.3 时序基础设施

UI 线程上的所有动画共享一个单一的时序源：**编排器（Choreographer）**。Choreographer 从显示子系统接收 VSYNC（垂直同步）信号，并在每一帧中按顺序分发五种回调类型：

```
// frameworks/base/core/java/android/view/Choreographer.java, lines 321-363

CALLBACK_INPUT       = 0   // Input events
CALLBACK_ANIMATION   = 1   // Animator frame callbacks
CALLBACK_INSETS_ANIMATION = 2   // WindowInsetsAnimation updates
CALLBACK_TRAVERSAL   = 3   // View measure/layout/draw
CALLBACK_COMMIT      = 4   // Post-draw commit; reports a corrected frame start time
```

`CALLBACK_COMMIT` 阶段在遍历之后运行，并提供一个更准确的帧真正开始时间的估计值，以便视图层次结构能够纠正由繁重的布局工作引起的延迟。请注意，在 Android 17 中，`AnimationHandler` 不再为每个动画器发布提交回调；早期版本中附加到每个 `ValueAnimator` 上的开始时间提交 / 抖动补偿钩子已被移除（参见 §14.3.12）。

`AnimationHandler` 向 Choreographer 注册一个 `FrameCallback`，在每次 VSYNC 时遍历所有已注册的 `AnimationFrameCallback` 实例——这包括每个正在运行的 `ValueAnimator` 和 `DynamicAnimation`。

```mermaid
sequenceDiagram
    participant VSYNC as Display VSYNC
    participant Choreo as Choreographer
    participant AH as AnimationHandler
    participant VA as ValueAnimator
    participant Obj as Target Object
    participant RT as RenderThread

    VSYNC->>Choreo: VSYNC signal
    Choreo->>AH: doFrame(frameTimeNanos)
    AH->>AH: doAnimationFrame(frameTime)
    AH->>VA: doAnimationFrame(frameTime)
    VA->>VA: animateValue(fraction)
    VA->>Obj: setValue(interpolated)
    Obj->>RT: invalidate / property push
    RT->>RT: draw frame
```

### 14.1.4 关键源码目录

| 目录 | 内容 | 行数（约） |
|---|---|---|
| `frameworks/base/core/java/android/view/animation/` | 视图动画类 | ~5,800 |
| `frameworks/base/core/java/android/animation/` | 属性动画框架 | ~13,400 |
| `frameworks/base/core/java/android/transition/` | 过渡框架 | ~9,200 |
| `frameworks/base/libs/hwui/` (Animator*) | 原生 HWUI 动画器 | ~830 |
| `frameworks/base/core/java/android/view/Choreographer.java` | 时序脉冲 | 1,741 |
| `frameworks/base/services/core/java/com/android/server/wm/` (anim) | WM 动画基础设施 | ~2,400 |
| `frameworks/base/libs/WindowManager/Shell/src/.../transition/` | Shell 过渡 | ~8,200 |
| `frameworks/base/libs/WindowManager/Shell/src/.../back/` | 预测性返回 | ~3,200 |
| `frameworks/base/core/java/com/android/internal/dynamicanimation/animation/` | 物理动画 | ~1,750 |

### 14.1.5 线程模型

理解每种动画类型在哪个线程上运行对于性能分析至关重要：

```mermaid
graph TD
    subgraph "UI Thread (Main Looper)"
        VA[ValueAnimator]
        OA[ObjectAnimator]
        AS[AnimatorSet]
        SA[SpringAnimation]
        FA[FlingAnimation]
        LT[LayoutTransition]
        TF[Transition Framework]
    end

    subgraph "RenderThread"
        HWUI[HWUI BaseRenderNodeAnimator]
        AVD[AnimatedVectorDrawable native]
        VPA[ViewPropertyAnimator native path]
    end

    subgraph "AnimationThread (system_server)"
        SAR[SurfaceAnimationRunner]
    end

    subgraph "SurfaceAnimationThread (system_server)"
        SATH[Surface animation handler]
    end

    subgraph "Shell Main Thread"
        ST[Shell Transitions]
        DTH[DefaultTransitionHandler]
        BAC[BackAnimationController]
    end
```

关键洞察是 **ViewPropertyAnimator** 和 **AnimatedVectorDrawable**（API 25+）在 RenderThread 上原生运行，使它们免受 UI 线程卡顿（jank）的影响。所有其他基于 Java 的动画都在 UI 线程上运行，容易受到垃圾收集、繁重的布局或其他主线程工作的干扰。

### 14.1.6 跨进程动画协作

现代 Android 动画通常跨越多个进程：

```mermaid
sequenceDiagram
    participant App as App Process
    participant SS as System Server (WM)
    participant Shell as Shell Process
    participant SF as SurfaceFlinger

    Note over App: User taps launcher icon
    App->>SS: startActivity()
    SS->>SS: Create Transition, collect windows
    SS->>SS: Wait for window draws
    SS->>Shell: onTransitionReady(TransitionInfo)
    Shell->>Shell: DefaultTransitionHandler.startAnimation()
    loop each frame
        Shell->>SF: SurfaceControl.Transaction
        SF->>SF: Compose and present
    end
    Shell->>SS: finishTransition()
    SS->>App: Activity fully visible
```

动画在 Shell 进程中运行，但它会影响来自 App 进程的 Surface。这种解耦意味着应用卡顿不会影响系统过渡动画。

### 14.1.7 动画持续时长与缩放比例

Android 中的所有动画都受全局动画缩放设置的影响。有三个独立的缩放因子：

| 设置 | 影响范围 | 默认值 |
|---|---|---|
| `animator_duration_scale` | 属性动画（ValueAnimator 等） | 1.0 |
| `window_animation_scale` | 窗口打开 / 关闭动画 | 1.0 |
| `transition_animation_scale` | Activity 过渡 | 1.0 |

这些设置可以通过开发者选项或以编程方式进行修改：

```bash
adb shell settings put global animator_duration_scale 2.0
adb shell settings put global window_animation_scale 0.5
adb shell settings put global transition_animation_scale 0
```

当任何缩放因子设置为 0 时，相应的动画将被禁用（立即完成）。

### 14.1.8 帧预算

在 60Hz 下，每帧的预算为 16.67ms。在 120Hz 下，预算为 8.33ms。动画回调必须在此预算的一小部分内完成，以便为布局、绘制和 GPU 工作留出时间：

| 阶段 | 60Hz 预算 | 120Hz 预算 |
|---|---|---|
| 输入回调（INPUT callbacks） | ~1ms | ~0.5ms |
| 动画回调（ANIMATION callbacks） | ~2ms | ~1ms |
| 内嵌动画（INSETS_ANIMATION） | ~0.5ms | ~0.3ms |
| 遍历（TRAVERSAL，布局 + 绘制） | ~10ms | ~5ms |
| GPU 渲染 | ~3ms | ~1.5ms |
| **合计** | **~16.5ms** | **~8.3ms** |

超出预算会导致掉帧（jank）。当跳过的帧数超过 30 时，Choreographer 会记录一条警告。
## 14.2 视图动画（View Animation，旧版）

### 14.2.1 概述

从 API 1 起就存在的原始动画框架，其工作原理是在绘制阶段对视图应用一个 `Transformation`（包含矩阵和透明度）。至关重要的是，视图动画**并不会改变视图的实际布局属性**——经历平移动画后的视图，其触摸事件仍然在原始位置接收。

源码目录：
`frameworks/base/core/java/android/view/animation/`（29 个文件）

### 14.2.2 Animation 基类

抽象类 `Animation`（共 1,363 行）定义了动画生命周期：

```
// frameworks/base/core/java/android/view/animation/Animation.java, lines 40-98

public abstract class Animation implements Cloneable {
    public static final int INFINITE = -1;
    public static final int RESTART = 1;
    public static final int REVERSE = 2;
    public static final int START_ON_FIRST_FRAME = -1;

    public static final int ABSOLUTE = 0;
    public static final int RELATIVE_TO_SELF = 1;
    public static final int RELATIVE_TO_PARENT = 2;

    public static final int ZORDER_NORMAL = 0;
    public static final int ZORDER_TOP = 1;
    public static final int ZORDER_BOTTOM = -1;
    ...
}
```

关键内部状态（第 110–237 行）：

| 字段 | 类型 | 用途 |
|---|---|---|
| `mEnded` | boolean | 动画结束时由 `getTransformation()` 置为 true |
| `mStarted` | boolean | 首帧时置为 true |
| `mCycleFlip` | boolean | 在 REVERSE 重复模式下翻转 |
| `mInitialized` | boolean | 播放前必须为 true |
| `mFillBefore` | boolean | 在开始前应用变换（默认 true） |
| `mFillAfter` | boolean | 结束后保持变换 |
| `mStartTime` | long | 绝对开始时间（毫秒） |
| `mDuration` | long | 一个周期的持续时间 |
| `mRepeatCount` | int | 重复次数（0 表示只播放一次） |
| `mRepeatMode` | int | RESTART 或 REVERSE |
| `mInterpolator` | Interpolator | 缓动曲线 |
| `mScaleFactor` | float | 轴心点的缩放因子 |

生命周期由 `getTransformation(long, Transformation)` 驱动，它计算已用时间，应用插值器，并调用抽象方法 `applyTransformation(float interpolatedTime, Transformation t)`。

```mermaid
stateDiagram-v2
    [*] --> NotStarted
    NotStarted --> Initialized: initialize w h pw ph
    Initialized --> Running: getTransformation first call
    Running --> Running: getTransformation each frame
    Running --> Repeating: repeat count not exhausted
    Repeating --> Running: next cycle
    Running --> Ended: duration exhausted
    Ended --> [*]
    Running --> Cancelled: cancel
    Cancelled --> [*]
```

### 14.2.3 变换（Transformation）

`Transformation` 类（第 32–80 行）封装了视图动画的产物：

```
// frameworks/base/core/java/android/view/animation/Transformation.java, lines 32-48

public class Transformation {
    public static final int TYPE_IDENTITY = 0x0;
    public static final int TYPE_ALPHA = 0x1;
    public static final int TYPE_MATRIX = 0x2;
    public static final int TYPE_BOTH = TYPE_ALPHA | TYPE_MATRIX;

    protected Matrix mMatrix;
    protected float mAlpha;
    protected int mTransformationType;
    ...
}
```

一个 `Transformation` 持有一个 `Matrix`（用于平移/旋转/缩放）和一个 `alpha` 值。`compose(Transformation)` 方法将两个变换叠加在一起，这就是 `AnimationSet` 组合子动画的方式。

### 14.2.4 具体的 Animation 子类

#### AlphaAnimation

最简单的动画——仅修改透明度分量：

```
// frameworks/base/core/java/android/view/animation/AlphaAnimation.java, lines 67-70

@Override
protected void applyTransformation(float interpolatedTime, Transformation t) {
    final float alpha = mFromAlpha;
    t.setAlpha(alpha + ((mToAlpha - alpha) * interpolatedTime));
}
```

注意 `willChangeTransformationMatrix()` 返回 false（第 73 行）——不修改矩阵，只做透明度混合。

#### TranslateAnimation（平移动画）

通过修改矩阵平移来移动视图：

```
// frameworks/base/core/java/android/view/animation/TranslateAnimation.java, lines 166-176

@Override
protected void applyTransformation(float interpolatedTime, Transformation t) {
    float dx = mFromXDelta;
    float dy = mFromYDelta;
    if (mFromXDelta != mToXDelta) {
        dx = mFromXDelta + ((mToXDelta - mFromXDelta) * interpolatedTime);
    }
    if (mFromYDelta != mToYDelta) {
        dy = mFromYDelta + ((mToYDelta - mFromYDelta) * interpolatedTime);
    }
    t.getMatrix().setTranslate(dx, dy);
}
```

`initialize()` 方法（第 179 行）解析数值类型：

- `ABSOLUTE`——直接使用像素值
- `RELATIVE_TO_SELF`——乘以视图自身的尺寸
- `RELATIVE_TO_PARENT`——乘以父容器的尺寸

#### RotateAnimation（旋转动画）

围绕可配置的轴心点旋转：

```
// frameworks/base/core/java/android/view/animation/RotateAnimation.java, lines 166-175

@Override
protected void applyTransformation(float interpolatedTime, Transformation t) {
    float degrees = mFromDegrees + ((mToDegrees - mFromDegrees) * interpolatedTime);
    float scale = getScaleFactor();
    if (mPivotX == 0.0f && mPivotY == 0.0f) {
        t.getMatrix().setRotate(degrees);
    } else {
        t.getMatrix().setRotate(degrees, mPivotX * scale, mPivotY * scale);
    }
}
```

#### ScaleAnimation（缩放动画）

支持轴心点的缩放；解析的起始/结束值可以是分数或尺寸：

```
// frameworks/base/core/java/android/view/animation/ScaleAnimation.java, lines 241-258

@Override
protected void applyTransformation(float interpolatedTime, Transformation t) {
    float sx = 1.0f;
    float sy = 1.0f;
    float scale = getScaleFactor();
    if (mFromX != 1.0f || mToX != 1.0f) {
        sx = mFromX + ((mToX - mFromX) * interpolatedTime);
    }
    if (mFromY != 1.0f || mToY != 1.0f) {
        sy = mFromY + ((mToY - mFromY) * interpolatedTime);
    }
    if (mPivotX == 0 && mPivotY == 0) {
        t.getMatrix().setScale(sx, sy);
    } else {
        t.getMatrix().setScale(sx, sy, scale * mPivotX, scale * mPivotY);
    }
}
```

### 14.2.5 AnimationSet（动画集合）

`AnimationSet`（553 行）将多个动画组合在一起同步播放。其 `getTransformation()` 方法按逆序遍历所有子动画，并调用 `compose()` 将它们的变换叠加在一起：

```
// frameworks/base/core/java/android/view/animation/AnimationSet.java, lines 390-423

@Override
public boolean getTransformation(long currentTime, Transformation t) {
    final int count = mAnimations.size();
    final ArrayList<Animation> animations = mAnimations;
    final Transformation temp = mTempTransformation;

    boolean more = false;
    boolean started = false;
    boolean ended = true;

    t.clear();

    for (int i = count - 1; i >= 0; --i) {
        final Animation a = animations.get(i);
        temp.clear();
        more = a.getTransformation(currentTime, temp, getScaleFactor()) || more;
        t.compose(temp);
        started = started || a.hasStarted();
        ended = a.hasEnded() && ended;
    }
    ...
}
```

像 `duration`、`fillBefore`、`fillAfter` 和 `repeatMode` 等属性可以通过属性标志（第 54–61 行）下推到子动画：

```
// AnimationSet.java, lines 54-61
private static final int PROPERTY_FILL_AFTER_MASK         = 0x1;
private static final int PROPERTY_FILL_BEFORE_MASK        = 0x2;
private static final int PROPERTY_REPEAT_MODE_MASK        = 0x4;
private static final int PROPERTY_START_OFFSET_MASK       = 0x8;
private static final int PROPERTY_SHARE_INTERPOLATOR_MASK = 0x10;
private static final int PROPERTY_DURATION_MASK           = 0x20;
private static final int PROPERTY_MORPH_MATRIX_MASK       = 0x40;
private static final int PROPERTY_CHANGE_BOUNDS_MASK      = 0x80;
```

### 14.2.6 插值器（Interpolators）

`android.view.animation` 包提供了 12 个内置插值器：

| 插值器 | 公式 / 行为 | 典型用途 |
|---|---|---|
| `AccelerateDecelerateInterpolator` | `cos((t+1)*PI)/2 + 0.5` | 默认；自然运动 |
| `AccelerateInterpolator` | `t^(2*factor)` | 退出动画 |
| `DecelerateInterpolator` | `1 - (1-t)^(2*factor)` | 进入动画 |
| `LinearInterpolator` | `t` | 匀速运动 |
| `BounceInterpolator` | 分段二次函数 | 结束时弹跳 |
| `OvershootInterpolator` | 三次方过冲 | 弹簧效果 |
| `AnticipateInterpolator` | 先回拉再射出 | 卡通蓄力效果 |
| `AnticipateOvershootInterpolator` | 兼具回拉和过冲 | 组合效果 |
| `CycleInterpolator` | `sin(2*PI*cycles*t)` | 抖动/摆动 |
| `PathInterpolator` | 自定义贝塞尔 / SVG 路径 | Material 运动 |
| `BackGestureInterpolator` | 返回手势曲线 | 预测性返回 |
| `BaseInterpolator` | 抽象基类 | 自定义实现 |

`AccelerateDecelerateInterpolator` 的公式非常简洁：

```
// frameworks/base/core/java/android/view/animation/AccelerateDecelerateInterpolator.java, line 39

public float getInterpolation(float input) {
    return (float)(Math.cos((input + 1) * Math.PI) / 2.0f) + 0.5f;
}
```

### 14.2.7 PathInterpolator（路径插值器）

`PathInterpolator` 于 API 21 引入，用于实现 Material Design 的运动效果，它把任意一条从 (0,0) 到 (1,1) 的 `Path` 映射为插值曲线。该路径被近似为离散的 (x,y) 点对，然后通过二分搜索找出任意输入 t 对应的 y 值：

```
// frameworks/base/core/java/android/view/animation/PathInterpolator.java, lines 207-237

@Override
public float getInterpolation(float t) {
    if (t <= 0) return 0;
    else if (t >= 1) return 1;

    // Binary search for the correct x to interpolate between.
    int startIndex = 0;
    int endIndex = mX.length - 1;
    while (endIndex - startIndex > 1) {
        int midIndex = (startIndex + endIndex) / 2;
        if (t < mX[midIndex]) {
            endIndex = midIndex;
        } else {
            startIndex = midIndex;
        }
    }
    float xRange = mX[endIndex] - mX[startIndex];
    if (xRange == 0) return mY[startIndex];
    float tInRange = t - mX[startIndex];
    float fraction = tInRange / xRange;
    float startY = mY[startIndex];
    float endY = mY[endIndex];
    return startY + (fraction * (endY - startY));
}
```

支持三种构造模式：

- **二次贝塞尔曲线**：`PathInterpolator(controlX, controlY)`——一个控制点
- **三次贝塞尔曲线**：`PathInterpolator(cx1, cy1, cx2, cy2)`——两个控制点
- **SVG 路径数据**：通过 XML 属性 `pathData`，经由 `PathParser` 解析

所有插值器都实现了 `NativeInterpolator` 接口，以提供原生句柄供 HWUI 的 RenderThread 动画使用。

### 14.2.8 视图动画类层次结构

```mermaid
classDiagram
    class Animation {
        <<abstract>>
        +applyTransformation(float, Transformation)*
        +initialize(int, int, int, int)
        +getTransformation(long, Transformation) boolean
        +start()
        +cancel()
        +setDuration(long)
        +setInterpolator(Interpolator)
        +setRepeatCount(int)
        +setRepeatMode(int)
        +setFillAfter(boolean)
        +setAnimationListener(AnimationListener)
    }
    class AlphaAnimation {
        -float mFromAlpha
        -float mToAlpha
    }
    class TranslateAnimation {
        -float mFromXDelta
        -float mToXDelta
        -float mFromYDelta
        -float mToYDelta
    }
    class RotateAnimation {
        -float mFromDegrees
        -float mToDegrees
        -float mPivotX
        -float mPivotY
    }
    class ScaleAnimation {
        -float mFromX, mToX
        -float mFromY, mToY
        -float mPivotX, mPivotY
    }
    class AnimationSet {
        -ArrayList~Animation~ mAnimations
        +addAnimation(Animation)
    }
    class ClipRectAnimation
    class ExtendAnimation
    class TranslateXAnimation
    class TranslateYAnimation

    Animation <|-- AlphaAnimation
    Animation <|-- TranslateAnimation
    Animation <|-- RotateAnimation
    Animation <|-- ScaleAnimation
    Animation <|-- AnimationSet
    Animation <|-- ClipRectAnimation
    Animation <|-- ExtendAnimation
    TranslateAnimation <|-- TranslateXAnimation
    TranslateAnimation <|-- TranslateYAnimation
```

### 14.2.9 视图动画的局限性

1. **不改变属性**：动画只施加视觉效果上的变换。视图的 `left`、`top`、`width`、`height` 并不会改变，因此命中测试仍使用原始边界。

2. **仅限视图**：无法对任意对象或非视图属性做动画。

3. **类型有限**：只支持矩阵（平移/旋转/缩放）和透明度。不支持颜色动画，也不支持任意类型值的动画。

4. **通过矩阵乘法组合**：`AnimationSet` 通过级联矩阵来组合动画，这限制了复杂的多属性协同。

这些局限性促使了 API 11 中属性动画（Property Animation）框架的出现。

### 14.2.10 getTransformation() 核心循环

视图动画的核心是 `getTransformation()` 方法，它负责为每一帧计算变换。以下是完整算法（第 1011–1079 行）：

```
// frameworks/base/core/java/android/view/animation/Animation.java, lines 1011-1079

public boolean getTransformation(long currentTime, Transformation outTransformation) {
    if (mStartTime == -1) {
        mStartTime = currentTime;
    }

    final long startOffset = getStartOffset();
    final long duration = mDuration;
    float normalizedTime;
    if (duration != 0) {
        normalizedTime = ((float) (currentTime - (mStartTime + startOffset))) /
                (float) duration;
    } else {
        // time is a step-change with a zero duration
        normalizedTime = currentTime < mStartTime ? 0.0f : 1.0f;
    }

    final boolean expired = normalizedTime >= 1.0f || isCanceled();
    mMore = !expired;

    if (!mFillEnabled) normalizedTime = Math.max(Math.min(normalizedTime, 1.0f), 0.0f);

    if ((normalizedTime >= 0.0f || mFillBefore) && (normalizedTime <= 1.0f || mFillAfter)) {
        if (!mStarted) {
            fireAnimationStart();
            mStarted = true;
            ...
        }
        if (mFillEnabled) normalizedTime = Math.max(Math.min(normalizedTime, 1.0f), 0.0f);
        if (mCycleFlip) {
            normalizedTime = 1.0f - normalizedTime;
        }
        getTransformationAt(normalizedTime, outTransformation);
    }

    if (expired) {
        if (mRepeatCount == mRepeated || isCanceled()) {
            if (!mEnded) {
                mEnded = true;
                guard.close();
                fireAnimationEnd();
            }
        } else {
            if (mRepeatCount > 0) {
                mRepeated++;
            }
            if (mRepeatMode == REVERSE) {
                mCycleFlip = !mCycleFlip;
            }
            mStartTime = -1;
            mMore = true;
            fireAnimationRepeat();
        }
    }
    ...
    return mMore;
}
```

该算法可分解为以下步骤：

1. **初始化开始时间**：在首次调用时，将 `mStartTime` 设置为 `currentTime`，以此实现 `START_ON_FIRST_FRAME` 行为。

2. **计算归一化时间**：`normalizedTime = (currentTime - startTime - offset) / duration`。该值位于 [0, 1] 区间，表示单个周期的进度。

3. **过期检查**：若 `normalizedTime >= 1.0`，表示当前周期已结束。

4. **填充钳制**：若 `mFillEnabled` 为 true，则将归一化时间钳制在 [0, 1] 内，避免外推。

5. **周期翻转**：在 REVERSE 重复模式下，`mCycleFlip` 会在每次重复时在 true/false 之间切换；当为 true 时，时间会被反向：`1.0 - normalizedTime`。

6. **应用变换**：`getTransformationAt()` 应用插值器，并调用子类的 `applyTransformation()`。

7. **重复处理**：如果动画已过期但重复次数未耗尽，则将 `mStartTime` 重置为 -1，并将 `mMore` 置为 true，以便在下一帧继续。

### 14.2.11 resolveSize：值类型解析

`resolveSize()` 方法（第 1185 行）根据动画值的类型将其转换为像素值：

```
// Animation.java, lines 1185-1196

protected float resolveSize(int type, float value, int size, int parentSize) {
    switch (type) {
        case ABSOLUTE:
            return value;
        case RELATIVE_TO_SELF:
            return size * value;
        case RELATIVE_TO_PARENT:
            return parentSize * value;
        default:
            return value;
    }
}
```

这使得如下 XML 声明成为可能：`android:fromXDelta="50%"`（相对于自身）或 `android:fromXDelta="50%p"`（相对于父容器）。

### 14.2.12 窗口管理器上下文中的视图动画

窗口管理器内部也会将视图动画用于旧版窗口过渡。`WindowAnimationSpec` 包装一个视图 `Animation`，将其应用到 `SurfaceControl` 而非 View 上。动画的 `Transformation` 矩阵会被转换为 `SurfaceControl.Transaction` 操作（setPosition、setMatrix、setAlpha）。

### 14.2.13 插值器的原生桥接

所有内置插值器都实现了 `NativeInterpolator`，它提供了返回原生句柄的 `createNativeInterpolator()` 方法。该句柄被 HWUI 用于在 RenderThread 上运行相同的插值曲线，而无需在每帧都跨越 JNI 边界：

```
// AccelerateDecelerateInterpolator.java, lines 43-47

/** @hide */
@Override
public long createNativeInterpolator() {
    return NativeInterpolatorFactory.createAccelerateDecelerateInterpolator();
}
```

位于 `frameworks/base/libs/hwui/Interpolator.cpp` 中的原生实现会精确复现 Java 的公式，从而确保 UI 线程与 RenderThread 动画在视觉上的一致性。

### 14.2.14 视图动画文件汇总

| 文件 | 行数 | 用途 |
|---|---|---|
| `Animation.java` | 1,363 | 抽象基类 |
| `AnimationSet.java` | 553 | 同步动画组 |
| `AnimationUtils.java` | ~400 | 加载辅助方法，currentAnimationTimeMillis |
| `Transformation.java` | ~220 | 矩阵 + alpha 容器 |
| `AlphaAnimation.java` | 89 | 透明度动画 |
| `TranslateAnimation.java` | 241 | 位置动画 |
| `RotateAnimation.java` | 183 | 旋转动画 |
| `ScaleAnimation.java` | 289 | 缩放动画 |
| `ClipRectAnimation.java` | ~80 | 裁剪区域动画 |
| `ExtendAnimation.java` | ~60 | 边缘伸展动画 |
| `TranslateXAnimation.java` | ~40 | 仅 X 轴平移（优化） |
| `TranslateYAnimation.java` | ~40 | 仅 Y 轴平移（优化） |
| `PathInterpolator.java` | 245 | 基于贝塞尔/路径的插值 |
| `AccelerateDecelerateInterpolator.java` | 48 | 默认余弦缓动 |
| `AccelerateInterpolator.java` | ~55 | 幂曲线加速 |
| `DecelerateInterpolator.java` | ~55 | 幂曲线减速 |
| `LinearInterpolator.java` | ~35 | 恒等函数 |
| `BounceInterpolator.java` | ~50 | 结束时弹跳 |
| `OvershootInterpolator.java` | ~60 | 三次方过冲 |
| `AnticipateInterpolator.java` | ~55 | 运动前回拉 |
| `AnticipateOvershootInterpolator.java` | ~70 | 回拉与过冲组合 |
| `CycleInterpolator.java` | ~45 | 正弦周期 |
| `BackGestureInterpolator.java` | ~60 | 返回手势曲线 |
| `BaseInterpolator.java` | ~30 | 插值器抽象基类 |
| `Interpolator.java` | ~10 | 继承 TimeInterpolator 的接口 |
| `LayoutAnimationController.java` | ~350 | 交错子动画 |
| `GridLayoutAnimationController.java` | ~200 | 基于网格的交错动画 |

---
## 14.3 属性动画（Property Animation）

### 14.3.1 概述

属性动画框架在 Android 3.0（API 11）中引入，是 Android 动画的现代主力。它能够对**任意 Java 对象**的**实际属性**进行动画——而不仅仅是视图。当你为 `View.setTranslationX` 设置动画时，该属性的值会真正发生改变，因此点击测试、布局和无障碍服务都会反映出动画后的状态。

源码目录：
`frameworks/base/core/java/android/animation/`（31 个文件，约 13,400 行）

### 14.3.2 核心类层次结构

```mermaid
classDiagram
    class Animator {
        <<abstract>>
        +start()
        +cancel()
        +end()
        +pause()
        +resume()
        +setDuration(long) Animator
        +setInterpolator(TimeInterpolator)
        +addListener(AnimatorListener)
        +isRunning() boolean
    }
    class ValueAnimator {
        -long mDuration = 300
        -long mStartDelay
        -int mRepeatCount
        -int mRepeatMode
        -TimeInterpolator mInterpolator
        -PropertyValuesHolder[] mValues
        +ofInt(int...) ValueAnimator$
        +ofFloat(float...) ValueAnimator$
        +ofArgb(int...) ValueAnimator$
        +ofObject(TypeEvaluator, Object...) ValueAnimator$
        +ofPropertyValuesHolder(PropertyValuesHolder...) ValueAnimator$
        +setEvaluator(TypeEvaluator)
        +getAnimatedValue() Object
        +addUpdateListener(AnimatorUpdateListener)
    }
    class ObjectAnimator {
        -Object mTarget
        -String mPropertyName
        -Property mProperty
        +ofFloat(Object, String, float...) ObjectAnimator$
        +ofInt(Object, String, int...) ObjectAnimator$
        +ofArgb(Object, String, int...) ObjectAnimator$
    }
    class AnimatorSet {
        -ArrayList~Node~ mNodes
        -ArrayMap~Animator,Node~ mNodeMap
        +playTogether(Animator...)
        +playSequentially(Animator...)
        +play(Animator) Builder
    }
    class TimeAnimator {
        +setTimeListener(TimeListener)
    }

    Animator <|-- ValueAnimator
    ValueAnimator <|-- ObjectAnimator
    Animator <|-- AnimatorSet
    ValueAnimator <|-- TimeAnimator
```

### 14.3.3 ValueAnimator 深入解析

`ValueAnimator.java`（1,776 行）是属性动画的引擎。

**关键字段**（第 96-279 行）：

```
// frameworks/base/core/java/android/animation/ValueAnimator.java

private static float sDurationScale = 1.0f;    // System-wide scale (line 96)
long mStartTime = -1;                          // First frame time (line 113)
float mSeekFraction = -1;                      // Seek position (line 119)
private long mDuration = 300;                  // Default 300ms (line 202)
private int mRepeatCount = 0;                  // Default: play once (line 211)
private int mRepeatMode = RESTART;             // RESTART or REVERSE (line 218)
private TimeInterpolator mInterpolator = sDefaultInterpolator;  // (line 237)
PropertyValuesHolder[] mValues;                // Animated properties (line 247)
HashMap<String, PropertyValuesHolder> mValuesMap;  // Name-to-PVH lookup
```

请注意，旧版本中存在的 `mStartTimeCommitted`“掉帧补偿”标志在 Android 17 中已被移除：用于调整起始时间的每个动画器提交回调已被删除（参见 §14.3.12）。

**时长缩放**：系统级的 `sDurationScale` 会对所有动画时长进行倍增。开发者选项中的“动画程序时长缩放”可修改此值。当该值设为 0 时，`areAnimatorsEnabled()` 会返回 false（第 394 行）：

```
// ValueAnimator.java, lines 394-396
public static boolean areAnimatorsEnabled() {
    return !(sDurationScale == 0);
}
```

**工厂方法**（第 417-515 行）：

| 工厂方法 | 求值器（Evaluator） | 描述 |
|---|---|---|
| `ofInt(int...)` | IntEvaluator | 整数范围 |
| `ofFloat(float...)` | FloatEvaluator | 浮点数范围 |
| `ofArgb(int...)` | ArgbEvaluator | sRGB 色彩空间中的颜色插值 |
| `ofObject(TypeEvaluator, Object...)` | 自定义 | 任意类型 |
| `ofPropertyValuesHolder(PVH...)` | 每个持有者独立 | 多属性动画 |

### 14.3.4 动画帧循环

当调用 `start()` 后，`ValueAnimator` 会将自己作为 `AnimationFrameCallback` 注册到 `AnimationHandler` 中。该处理器会调度一个 Choreographer 帧回调。每个 VSYNC 到来时：

```mermaid
sequenceDiagram
    participant C as Choreographer
    participant AH as AnimationHandler
    participant VA as ValueAnimator
    participant PVH as PropertyValuesHolder
    participant KFS as KeyframeSet
    participant TE as TypeEvaluator
    participant Target as Target Object

    C->>AH: mFrameCallback.doFrame(frameTimeNanos)
    AH->>AH: doAnimationFrame(frameTime)
    loop for each AnimationFrameCallback
        AH->>VA: doAnimationFrame(frameTime)
        VA->>VA: animateBasedOnTime(currentTime)
        Note over VA: compute fraction from elapsed time
        VA->>VA: animateValue(fraction)
        Note over VA: apply interpolator to get interpolated fraction
        loop for each PropertyValuesHolder
            VA->>PVH: calculateValue(interpolatedFraction)
            PVH->>KFS: getValue(fraction)
            KFS->>TE: evaluate(fraction, startValue, endValue)
            TE-->>PVH: interpolated value
        end
        VA->>VA: notify AnimatorUpdateListeners
    end
```

`animateBasedOnTime()` 中的核心计时逻辑（简化版）：

1. 计算 `currentIterationFraction = (currentTime - startTime) / duration`
2. 处理重复：除以总迭代次数得到 `overallFraction`
3. 对于 REVERSE 模式，在奇数迭代时反转分数值
4. 调用 `animateValue(fraction)`，该方法会应用插值器（Interpolator）

### 14.3.5 ObjectAnimator

`ObjectAnimator`（1,004 行）继承自 `ValueAnimator`，它会将动画计算出的值直接设置到目标对象上。它通过两种机制来解析目标属性：

1. **属性名称（字符串）**：使用反射查找 `setFoo()` / `getFoo()` 方法。为了最佳性能，针对 `float` 和 `int` 返回类型提供了优化的 JNI 路径。

2. **属性对象**：使用 `Property<T, V>` 抽象，可以完全避免反射。

```
// frameworks/base/core/java/android/animation/ObjectAnimator.java, lines 69-80

public final class ObjectAnimator extends ValueAnimator {
    private Object mTarget;
    private String mPropertyName;
    private Property mProperty;
    private boolean mAutoCancel = false;
    ...
}
```

常用工厂方法：

- `ObjectAnimator.ofFloat(view, "translationX", 0f, 100f)`
- `ObjectAnimator.ofFloat(view, View.TRANSLATION_X, 0f, 100f)` —— 推荐用法，无需反射
- `ObjectAnimator.ofArgb(view, "backgroundColor", Color.RED, Color.BLUE)`

### 14.3.6 PropertyValuesHolder

`PropertyValuesHolder`（1,729 行）封装了一个待动画的属性：它的名称 / Property 引用、setter / getter 方法、关键帧集合和类型求值器。

```
// frameworks/base/core/java/android/animation/PropertyValuesHolder.java, lines 38-78

public class PropertyValuesHolder implements Cloneable {
    String mPropertyName;
    protected Property mProperty;
    Method mSetter = null;
    private Method mGetter = null;
    Class mValueType;
    Keyframes mKeyframes = null;
    ...
}
```

该类为每个类维护了 setter/getter 方法的静态缓存，以避免重复的反射操作：

```
// PropertyValuesHolder.java, lines 92-97
private static Class[] FLOAT_VARIANTS = {float.class, Float.class, double.class,
    int.class, Double.class, Integer.class};
private static Class[] INTEGER_VARIANTS = {int.class, Integer.class, float.class,
    double.class, Float.class, Double.class};
```

### 14.3.7 关键帧（Keyframe）与类型求值器（TypeEvaluator）

`Keyframe` 类定义了一个在特定分数（0.0 到 1.0）处的值。`KeyframeSet` 持有有序的关键帧集合，并在相邻关键帧之间执行插值。

内置求值器：

| 求值器 | 操作 |
|---|---|
| `IntEvaluator` | `startValue + (int)(fraction * (endValue - startValue))` |
| `FloatEvaluator` | `startValue + fraction * (endValue - startValue)` |
| `ArgbEvaluator` | sRGB 色彩空间中各通道独立插值 |
| `PointFEvaluator` | 对 PointF 的 x、y 独立插值 |
| `RectEvaluator` | 对 Rect 的 left/top/right/bottom 插值 |
| `IntArrayEvaluator` | 按元素对 int 数组进行插值 |
| `FloatArrayEvaluator` | 按元素对 float 数组进行插值 |

### 14.3.8 AnimatorSet 与依赖图

`AnimatorSet`（2,280 行）使用基于节点的内部结构，将多个 `Animator` 实例组织成一个依赖图：

```mermaid
graph LR
    subgraph AnimatorSet
        A[Node: fadeIn] -->|before| B[Node: moveRight]
        A -->|before| C[Node: scaleUp]
        B -->|before| D[Node: colorChange]
        C -->|before| D
    end
```

Builder API 用于链接依赖关系：

```java
AnimatorSet set = new AnimatorSet();
set.play(fadeIn).before(moveRight);
set.play(fadeIn).before(scaleUp);
set.play(moveRight).before(colorChange);
set.play(scaleUp).before(colorChange);
```

内部实现中，AnimatorSet 使用一个按时间排序的 `AnimationEvent` 列表（第 90 行）。每帧它会处理时间已到达的事件，根据需要启动或结束子动画器。

### 14.3.9 AnimationHandler 与后台暂停

`AnimationHandler`（515 行）管理每个线程的动画循环。

关键机制 —— **后台暂停**（第 271-287 行）：当进程中的所有窗口都转入后台时，`AnimationHandler` 会暂停所有无限时长的动画器以节省 CPU。它通过 `mAnimatorRequestors` 跟踪可见性：

```
// frameworks/base/core/java/android/animation/AnimationHandler.java, lines 271-287

private Choreographer.FrameCallback mPauser = frameTimeNanos -> {
    if (mAnimatorRequestors.size() > 0) {
        return;  // something re-enabled since scheduling
    }
    for (int i = 0; i < mAnimationCallbacks.size(); ++i) {
        AnimationFrameCallback callback = mAnimationCallbacks.get(i);
        if (callback instanceof Animator) {
            Animator animator = ((Animator) callback);
            if (animator.getTotalDuration() == Animator.DURATION_INFINITE
                    && !animator.isPaused()) {
                mPausedAnimators.add(animator);
                animator.pause();
            }
        }
    }
};
```

### 14.3.10 ValueAnimator.start() 完整流程

`start()` 方法（约第 1100-1160 行）编排了整个动画的启动序列。详细流程如下：

```mermaid
flowchart TD
    A[start called] --> B{Looper exists?}
    B -->|No| ERR[throw AndroidRuntimeException]
    B -->|Yes| C[Set mReversing, mStarted=true]
    C --> D[mLastFrameTime = -1, mStartTime = -1]
    D --> E[addAnimationCallback to AnimationHandler]
    E --> F{startDelay == 0 OR seeked?}
    F -->|Yes| G[startAnimation]
    F -->|No| H[Wait for delay to elapse]
    G --> I[initAnimation -- init all PropertyValuesHolders]
    I --> J[mRunning = true]
    J --> K[notifyStartListeners]
    K --> L[setCurrentPlayTime 0]
    L --> M[animateValue with fraction 0]
    M --> N[Return -- first frame will come via Choreographer]
```

关键实现细节 —— `addAnimationCallback(0)`（约第 1126 行）会调用到 `AnimationHandler.addAnimationFrameCallback()`，该方法会：

1. 将此 ValueAnimator 添加到 `mAnimationCallbacks` 列表中
2. 如果这是第一个回调，则将 `mFrameCallback` 发送到 Choreographer
3. 如果存在延迟，将延迟的起始时间存储到 `mDelayedCallbackStartTime`

### 14.3.11 animateBasedOnTime() 算法

该方法（第 1373-1398 行）每帧被调用，将挂钟时间转换为动画分数：

```
// ValueAnimator.java, lines 1373-1398

boolean animateBasedOnTime(long currentTime) {
    boolean done = false;
    if (mRunning) {
        final long scaledDuration = getScaledDuration();
        final float fraction = scaledDuration > 0 ?
                (float)(currentTime - mStartTime) / scaledDuration : 1f;
        final float lastFraction = mOverallFraction;
        final boolean newIteration = (int) fraction > (int) lastFraction;
        final boolean lastIterationFinished = (fraction >= mRepeatCount + 1) &&
                (mRepeatCount != INFINITE);
        if (scaledDuration == 0) {
            done = true;
        } else if (newIteration && !lastIterationFinished) {
            notifyListeners(AnimatorCaller.ON_REPEAT, false);
        } else if (lastIterationFinished) {
            done = true;
        }
        mOverallFraction = clampFraction(fraction);
        float currentIterationFraction = getCurrentIterationFraction(
                mOverallFraction, mReversing);
        animateValue(currentIterationFraction);
    }
    return done;
}
```

注意 `getScaledDuration()` 如何应用系统级的时长缩放：
```
private long getScaledDuration() {
    return (long)(mDuration * resolveDurationScale());
}
```

### 14.3.12 起始时间修正与已移除的提交钩子

在 Android 16 及更早版本中，`ValueAnimator` 会在 Choreographer 的 `CALLBACK_COMMIT` 阶段注册一个针对每个动画器的提交回调（`commitAnimationFrame`），并由 `mStartTimeCommitted` 标志控制。其作用是在动画的第一帧因繁重的布局工作而延迟时，将 `mStartTime` 向前微调，以避免动画一旦最终运行时突然“跳到”后面的位置。

在 Android 17 中，这个钩子已被**移除**：`ValueAnimator` 不再有 `commitAnimationFrame` 或 `mStartTimeCommitted`，`AnimationHandler` 也不再为已注册的动画器发送提交回调（比较 §14.3.17 中 `doAnimationFrame()` 的函数体 —— 它仅分派帧回调，没有其他操作）。`CALLBACK_COMMIT` 阶段仍然存在于 Choreographer（`frameworks/base/core/java/android/view/Choreographer.java`，第 363 行），并被视图层次结构自身用于在遍历后报告修正后的帧开始时间，但属性动画框架不再参与其中。

`ValueAnimator` 仍然跟踪 `mLastFrameTime`（第 161 行）以进行首帧检测和处理开始延迟；被移除的是旧提交回调所执行的显式起始时间微调。

### 14.3.13 时长缩放与无障碍

系统级的 `sDurationScale` 受三种设置影响：

1. **开发者选项 > 动画程序时长缩放**：0.5x、1x、2x、5x、10x
2. **省电模式**：可能将缩放设为 0 以禁用所有动画
3. **代码方式**：`ValueAnimator.setDurationScale()`（隐藏 API）

当 `sDurationScale` 为 0 时，`areAnimatorsEnabled()` 返回 false，动画会立即完成。这对于以下情况至关重要：

- 无障碍测试（验证界面在无动画时是否正常工作）
- 性能测试（消除动画开销）
- 电池续航

应用可以监听缩放变化：

```java
ValueAnimator.registerDurationScaleChangeListener(scale -> {
    // Adjust behavior when animation scale changes
    if (scale == 0) {
        // Animations are disabled
    }
});
```

### 14.3.14 ObjectAnimator 自动取消

当 `mAutoCancel` 为 true 时，启动一个 ObjectAnimator 会自动取消任何正在运行的、针对相同对象和属性的 ObjectAnimator：

```java
ObjectAnimator anim = ObjectAnimator.ofFloat(view, "alpha", 1f);
anim.setAutoCancel(true);
anim.start();
// Starting another alpha animation on the same view
// will cancel the first one automatically
```

这是 `ViewPropertyAnimator` 实现平滑取消的机制 —— 每次调用 `view.animate().alpha()` 都会取消之前的透明度动画。

### 14.3.15 StateListAnimator

`StateListAnimator` 将视图状态（pressed、focused、selected 等）映射到 `Animator` 对象，从而实现状态驱动的动画。它常用于 Material Design 的阴影高度变化：

```xml
<selector>
    <item android:state_pressed="true">
        <objectAnimator android:propertyName="translationZ"
            android:duration="100" android:valueTo="6dp"/>
    </item>
    <item>
        <objectAnimator android:propertyName="translationZ"
            android:duration="100" android:valueTo="0dp"/>
    </item>
</selector>
```

### 14.3.16 属性动画文件概要

| 文件 | 行数 | 用途 |
|---|---|---|
| `Animator.java` | ~850 | 所有动画器的抽象基类 |
| `ValueAnimator.java` | 1,776 | 核心时序引擎 |
| `ObjectAnimator.java` | 1,004 | 属性目标动画器 |
| `AnimatorSet.java` | 2,272 | 多动画器编排 |
| `PropertyValuesHolder.java` | 1,729 | 单属性数值管理 |
| `AnimationHandler.java` | 515 | 帧回调管理器 |
| `Keyframe.java` | ~300 | 单个时间/数值对 |
| `KeyframeSet.java` | ~300 | 有序关键帧集合 |
| `FloatKeyframeSet.java` | ~150 | 优化的浮点关键帧 |
| `IntKeyframeSet.java` | ~150 | 优化的整数关键帧 |
| `PathKeyframes.java` | ~200 | 基于路径的关键帧 |
| `ArgbEvaluator.java` | ~90 | 颜色插值 |
| `FloatEvaluator.java` | ~40 | 浮点插值 |
| `IntEvaluator.java` | ~40 | 整数插值 |
| `PointFEvaluator.java` | ~60 | PointF 插值 |
| `RectEvaluator.java` | ~70 | Rect 插值 |
| `LayoutTransition.java` | ~1,000 | ViewGroup 布局变化动画 |
| `AnimatorInflater.java` | ~700 | XML 资源加载 |
| `TimeAnimator.java` | ~100 | 原始帧时序 |
| `RevealAnimator.java` | ~60 | 圆形揭示支持 |
| `StateListAnimator.java` | ~250 | 状态驱动动画 |
| `TypeConverter.java` | ~60 | 类型转换支持 |
| `BidirectionalTypeConverter.java` | ~40 | 双向转换 |

### 14.3.17 AnimationHandler.doAnimationFrame() 深入解析

每帧的动画分派（第 376-389 行）是动画循环的核心。在 Android 17 中，它已被简化 —— 仅分派每个到期的帧回调，没有其他操作：

```
// AnimationHandler.java, lines 376-389

private void doAnimationFrame(long frameTime) {
    long currentTime = SystemClock.uptimeMillis();
    final int size = mAnimationCallbacks.size();
    for (int i = 0; i < size; i++) {
        final AnimationFrameCallback callback = mAnimationCallbacks.get(i);
        if (callback == null) {
            continue;
        }
        if (isCallbackDue(callback, currentTime)) {
            callback.doAnimationFrame(frameTime);
        }
    }
    cleanUpList();
}
```

关键细节：

1. **空值检查**：在遍历期间，回调可能被 `removeCallback()` 置为空。循环结束后会清理列表。
2. **延迟检查**：`isCallbackDue()` 通过比较 `mDelayedCallbackStartTime` 来检查启动延迟是否已结束。
3. **不再有提交回调**：更早的版本会在此处为每个动画器发送一个提交回调（用于 §14.3.12 的起始时间掉帧补偿）。该路径在 Android 17 中已被移除 —— 循环在调用每个到期回调的 `doAnimationFrame` 后结束。

### 14.3.18 AnimationFrameCallbackProvider

`AnimationHandler` 使用一个可插拔的回调提供器作为其时序源。在 Android 17 中，`AnimationFrameCallbackProvider` 接口已缩减为三个方法（`postCommitCallback` 和 `getFrameTime` 成员随着 §14.3.12 的提交钩子被一并移除）。默认实现包装了 Choreographer：

```java
// frameworks/base/core/java/android/animation/AnimationHandler.java, lines 468-510

private class MyFrameCallbackProvider implements AnimationFrameCallbackProvider {
    final Choreographer mChoreographer = Choreographer.getInstance();

    @Override
    public void postFrameCallback(Choreographer.FrameCallback callback) {
        mChoreographer.postFrameCallback(callback);
    }

    @Override
    public long getFrameDelay() {
        return Choreographer.getFrameDelay();
    }

    @Override
    public void setFrameDelay(long delay) {
        Choreographer.setFrameDelay(delay);
    }
}

// The interface itself (lines 510-514):
public interface AnimationFrameCallbackProvider {
    void postFrameCallback(Choreographer.FrameCallback callback);
    long getFrameDelay();
    void setFrameDelay(long delay);
}
```

为了便于测试，可以使用自定义提供器替换 Choreographer，用受控的时钟实现确定性的动画测试。

### 14.3.19 AnimationHandler 中的自动取消

当一个新的 `ObjectAnimator` 以 `setAutoCancel(true)` 启动时，`AnimationHandler.autoCancelBasedOn()`（第 431 行）会扫描所有运行中的回调，并取消任何针对同一对象上相同属性的 `ObjectAnimator`：

```
// AnimationHandler.java, lines 431-441

void autoCancelBasedOn(ObjectAnimator objectAnimator) {
    for (int i = mAnimationCallbacks.size() - 1; i >= 0; i--) {
        AnimationFrameCallback cb = mAnimationCallbacks.get(i);
        if (cb == null) {
            continue;
        }
        if (objectAnimator.shouldAutoCancel(cb)) {
            ((Animator) mAnimationCallbacks.get(i)).cancel();
        }
    }
}
```

这可以避免多个冲突的动画器竞争设置同一个属性的常见 bug。

### 14.3.20 AnimatorSet 的节点与事件系统

AnimatorSet 使用内部的 `Node` 类来表示依赖图中的每个子动画器。`Builder` API 用于构建节点间的关系：

```java
// AnimatorSet internal structure
class Node implements Cloneable {
    Animator mAnimation;
    ArrayList<Node> mChildNodes = null;
    boolean mEnded = false;
    ArrayList<Node> mSiblings;       // "with" relationships
    ArrayList<Node> mParents;        // "after" dependencies
}

class AnimationEvent {
    static final int ANIMATION_START = 0;
    static final int ANIMATION_DELAY_ENDED = 1;
    static final int ANIMATION_END = 2;
    Node mNode;
    int mEvent;
}
```

`mEvents` 列表包含所有按时间排序的开始和结束事件。在动画过程中，AnimatorSet 遍历该列表，并在事件的时间到达时触发它们。

```mermaid
graph TD
    subgraph "AnimatorSet Internal Graph"
        R[Root Node - delay animator]
        R --> A[Node A - fadeIn]
        R --> B[Node B - moveRight]
        A --> C[Node C - scaleUp - after A]
        B --> C
        C --> D[Node D - colorChange - after C]
    end

    subgraph "Events Timeline"
        E1["t=0: A start, B start"] --> E2["t=300ms: A end"]
        E2 --> E3["t=300ms: C start"]
        E3 --> E4["t=500ms: B end"]
        E4 --> E5["t=600ms: C end"]
        E5 --> E6["t=600ms: D start"]
        E6 --> E7["t=900ms: D end"]
    end
```

### 14.3.21 LayoutTransition

`LayoutTransition`（属于 `android.animation` 包）在视图被添加到 ViewGroup 或从中移除时，提供自动动画。它定义了五种动画类型：

| 常量 | 何时触发 | 默认动画 |
|---|---|---|
| `APPEARING` | 视图变为可见 | 淡入（透明度 0 到 1） |
| `DISAPPEARING` | 视图变为不可见 | 淡出（透明度 1 到 0） |
| `CHANGE_APPEARING` | 其他视图为腾出空间而移动 | 边界变化 |
| `CHANGE_DISAPPEARING` | 其他视图填补空缺 | 边界变化 |
| `CHANGING` | 无增删的布局变化 | 边界变化 |

默认情况下，`DISAPPEARING` 和 `CHANGE_APPEARING` 立即开始；`APPEARING` 和 `CHANGE_DISAPPEARING` 则在默认时长后开始，从而形成自然的时序效果。

---
## 14.4 过渡框架（Transition Framework）

### 14.4.1 总览

过渡框架（API 19+）可自动检测视图层级两种状态（“场景”）之间的属性变化，并创建适当的动画。开发者无需手动计算起始值和结束值，只需描述**要过渡什么**，框架便会自动确定**如何过渡**。

源码目录：
`frameworks/base/core/java/android/transition/` （33个文件，约9,200行）

### 14.4.2 核心概念

```mermaid
graph TD
    A[Scene A - Start State] --> B[TransitionManager.go or beginDelayedTransition]
    B --> C[Capture Start Values]
    C --> D[Apply Scene Change]
    D --> E[Capture End Values]
    E --> F[Diff Start vs End]
    F --> G[Create Animators for differences]
    G --> H[Run Animations]
    H --> I[Scene B - End State]
```

### 14.4.3 过渡基类（Transition Base Class）

`Transition.java`（2,451行）是抽象基类。每个子类必须实现三个方法：

1. `captureStartValues(TransitionValues)` -- 在场景变化前记录属性值
2. `captureEndValues(TransitionValues)` -- 在场景变化后记录属性值
3. `createAnimator(ViewGroup, TransitionValues, TransitionValues)` -- 返回一个 `Animator`（动画器）用于检测到的变化

`TransitionValues` 是一个简单的容器：

```java
public class TransitionValues {
    public View view;
    public final Map<String, Object> values = new ArrayMap<>();
}
```

### 14.4.4 内置过渡

```mermaid
classDiagram
    class Transition {
        <<abstract>>
        +captureStartValues(TransitionValues)*
        +captureEndValues(TransitionValues)*
        +createAnimator(ViewGroup, TransitionValues, TransitionValues)* Animator
        +setDuration(long) Transition
        +setInterpolator(TimeInterpolator) Transition
        +addTarget(View) Transition
        +excludeTarget(View, boolean) Transition
    }
    class Visibility {
        <<abstract>>
        +onAppear(ViewGroup, View, TransitionValues, TransitionValues) Animator
        +onDisappear(ViewGroup, View, TransitionValues, TransitionValues) Animator
    }
    class Fade {
        +IN : int
        +OUT : int
    }
    class Slide
    class Explode
    class ChangeBounds {
        -PROPNAME_BOUNDS
        -PROPNAME_CLIP
        -PROPNAME_PARENT
    }
    class ChangeTransform
    class ChangeClipBounds
    class ChangeImageTransform
    class ChangeScroll
    class Crossfade
    class Recolor
    class Rotate
    class TransitionSet {
        +ORDERING_TOGETHER : int
        +ORDERING_SEQUENTIAL : int
        +addTransition(Transition) TransitionSet
    }
    class AutoTransition

    Transition <|-- Visibility
    Transition <|-- ChangeBounds
    Transition <|-- ChangeTransform
    Transition <|-- ChangeClipBounds
    Transition <|-- ChangeImageTransform
    Transition <|-- ChangeScroll
    Transition <|-- Crossfade
    Transition <|-- Recolor
    Transition <|-- Rotate
    Transition <|-- TransitionSet
    Visibility <|-- Fade
    Visibility <|-- Slide
    Visibility <|-- Explode
    TransitionSet <|-- AutoTransition
```

### 14.4.5 ChangeBounds（边界变化过渡）

`ChangeBounds`（最复杂的内置过渡）捕获五个属性：

```
// frameworks/base/core/java/android/transition/ChangeBounds.java, lines 58-69

private static final String PROPNAME_BOUNDS = "android:changeBounds:bounds";
private static final String PROPNAME_CLIP = "android:changeBounds:clip";
private static final String PROPNAME_PARENT = "android:changeBounds:parent";
private static final String PROPNAME_WINDOW_X = "android:changeBounds:windowX";
private static final String PROPNAME_WINDOW_Y = "android:changeBounds:windowY";
```

它创建一个 `AnimatorSet`，使用自定义 `Property` 对象（`TOP_LEFT_PROPERTY`、`BOTTOM_RIGHT_PROPERTY`）上的 `ObjectAnimator` 对视图边界进行动画处理，这些属性对象内部调用 `View.setLeft()`、`View.setTop()` 等。

### 14.4.6 Fade（淡入淡出过渡）

`Fade` 继承自 `Visibility`，用于动画透明度变化：

```
// frameworks/base/core/java/android/transition/Fade.java, lines 61-99

public class Fade extends Visibility {
    static final String PROPNAME_TRANSITION_ALPHA = "android:fade:transitionAlpha";
    public static final int IN = Visibility.MODE_IN;
    public static final int OUT = Visibility.MODE_OUT;
    ...
}
```

`Visibility` 基类处理了检测视图是出现（变为 `VISIBLE` 或被添加）还是消失（变为 `GONE`/`INVISIBLE` 或被移除）的复杂逻辑。对于消失的视图，它使用 `ViewGroupOverlay` 在淡出期间保持视图可见。

### 14.4.7 TransitionManager（过渡管理器）

`TransitionManager`（470行）是运行过渡的入口点。最常用的 API：

```java
// In-place transition on current hierarchy
TransitionManager.beginDelayedTransition(viewGroup, new AutoTransition());
// ... modify views ...
// Framework captures end values on next layout pass and runs animations
```

默认过渡是 `AutoTransition`，它是一个 `TransitionSet`，按顺序包含 `Fade(OUT)`、`ChangeBounds` 和 `Fade(IN)`。

### 14.4.8 Scene（场景）

`Scene` 表示视图层级的一个快照。它可以从布局资源创建，也可以从当前状态捕获：

```java
Scene scene = Scene.getSceneForLayout(sceneRoot, R.layout.scene_b, context);
TransitionManager.go(scene, new ChangeBounds());
```

### 14.4.9 过渡匹配算法

过渡框架的一个关键方面是它如何在起始状态和结束状态之间匹配视图。`Transition` 类定义了四种匹配策略，按可配置的顺序应用：

```
// frameworks/base/core/java/android/transition/Transition.java, lines 131-167

public static final int MATCH_INSTANCE = 0x1;   // Same View object
public static final int MATCH_NAME = 0x2;        // Same transitionName
public static final int MATCH_ID = 0x3;           // Same view ID
public static final int MATCH_ITEM_ID = 0x4;      // Same adapter item ID

private static final int[] DEFAULT_MATCH_ORDER = {
    MATCH_NAME,
    MATCH_INSTANCE,
    MATCH_ID,
    MATCH_ITEM_ID,
};
```

默认顺序是：先按过渡名称，然后按实例，再按 ID，最后按项目 ID。这个顺序很重要，因为一旦起始状态中的某个视图与结束状态中的某个视图匹配，两者都会从未匹配视图池中移除。

```mermaid
flowchart TD
    A[Start: Collect all start views] --> B[End: Collect all end views]
    B --> C[Match by MATCH_NAME]
    C --> D[Match by MATCH_INSTANCE]
    D --> E[Match by MATCH_ID]
    E --> F[Match by MATCH_ITEM_ID]
    F --> G[Remaining unmatched start views -> appeared/disappeared]
    G --> H[Create animators for each matched pair]
```

### 14.4.10 Transition 内部状态

`Transition` 基类维护着大量的内部状态（第179-252行）：

```
// Transition.java, lines 179-252 (key fields)

private String mName = getClass().getName();
long mStartDelay = -1;
long mDuration = -1;
TimeInterpolator mInterpolator = null;
ArrayList<Integer> mTargetIds = new ArrayList<>();
ArrayList<View> mTargets = new ArrayList<>();
ArrayList<String> mTargetNames = null;
ArrayList<Class> mTargetTypes = null;
// ... exclude lists ...
private TransitionValuesMaps mStartValues = new TransitionValuesMaps();
private TransitionValuesMaps mEndValues = new TransitionValuesMaps();
TransitionSet mParent = null;
int[] mMatchOrder = DEFAULT_MATCH_ORDER;
ArrayList<Animator> mCurrentAnimators = new ArrayList<>();
TransitionPropagation mPropagation;
EpicenterCallback mEpicenterCallback;
PathMotion mPathMotion = STRAIGHT_PATH_MOTION;
```

请注意，duration、startDelay 和 interpolator 都默认为 -1/null，这意味着使用动画器自身的值。只有在 `Transition` 上显式设置时，它们才会覆盖子动画器。

### 14.4.11 TransitionValues 容器

对于每个视图，`captureStartValues()` 和 `captureEndValues()` 填充一个 `TransitionValues` 映射。惯例是使用完全限定键：

```java
// In ChangeBounds:
private static final String PROPNAME_BOUNDS = "android:changeBounds:bounds";
private static final String PROPNAME_CLIP = "android:changeBounds:clip";
private static final String PROPNAME_PARENT = "android:changeBounds:parent";
private static final String PROPNAME_WINDOW_X = "android:changeBounds:windowX";
private static final String PROPNAME_WINDOW_Y = "android:changeBounds:windowY";
```

这种命名空间方式可以防止多个过渡为同一视图捕获值时发生冲突。

### 14.4.12 TransitionSet 顺序

`TransitionSet` 可以同时或按顺序运行子过渡：

```java
// Together (default) - all children run simultaneously
TransitionSet set = new TransitionSet();
set.setOrdering(TransitionSet.ORDERING_TOGETHER);
set.addTransition(new Fade(Fade.OUT));
set.addTransition(new ChangeBounds());
set.addTransition(new Fade(Fade.IN));

// Sequential - children run one after another
TransitionSet seq = new TransitionSet();
seq.setOrdering(TransitionSet.ORDERING_SEQUENTIAL);
seq.addTransition(new Fade(Fade.OUT));   // First: fade out
seq.addTransition(new ChangeBounds());    // Then: move
seq.addTransition(new Fade(Fade.IN));     // Finally: fade in
```

`AutoTransition` 是一个预构建的顺序 `TransitionSet`：

```java
// AutoTransition = Fade(OUT) -> ChangeBounds -> Fade(IN) (sequential)
public class AutoTransition extends TransitionSet {
    public AutoTransition() {
        setOrdering(ORDERING_SEQUENTIAL);
        addTransition(new Fade(Fade.OUT));
        addTransition(new ChangeBounds());
        addTransition(new Fade(Fade.IN));
    }
}
```

### 14.4.13 目标过滤

过渡可以针对特定视图：

```java
transition.addTarget(R.id.my_view);           // By ID
transition.addTarget("hero_image");            // By transition name
transition.addTarget(TextView.class);          // By class
transition.addTarget(specificView);             // By instance

transition.excludeTarget(R.id.toolbar, true);  // Exclude by ID
transition.excludeTarget(Button.class, true);  // Exclude by class
transition.excludeChildren(R.id.list, true);   // Exclude subtree
```

当未指定目标时，过渡将对场景根视图中的所有视图进行操作。

### 14.4.14 Explode（爆炸效果）和 Slide（滑动效果）

`Explode` 继承自 `Visibility`，将视图从震中点向外（或向内）移动。它使用 `CircularPropagation` 来错开动画，使得距离中心较远的视图开始得更晚：

```mermaid
graph TD
    subgraph "Explode Transition"
        CENTER[Epicenter] --> A[View A - short delay]
        CENTER --> B[View B - medium delay]
        CENTER --> C[View C - long delay]
        CENTER --> D[View D - longest delay]
    end
```

`Slide` 将视图从/向指定边缘（顶部、底部、左边、右边）移动，并使用 `SidePropagation` 创建波浪效果。

### 14.4.15 传播和运动路径

**TransitionPropagation** 控制在过渡期间目标动画的顺序。内置传播器：

- `CircularPropagation` -- 从中心点辐射（`Explode` 使用）
- `SidePropagation` -- 从边缘传播（`Slide` 使用）

**PathMotion** 控制动画属性所遵循的路径：

- `ArcMotion` -- 起始位置和结束位置之间的弯曲弧线
- `PatternPathMotion` -- 自定义路径模式

### 14.4.16 过渡框架架构

```mermaid
sequenceDiagram
    participant App
    participant TM as TransitionManager
    participant T as Transition
    participant VG as ViewGroup
    participant VTO as ViewTreeObserver

    App->>TM: beginDelayedTransition(viewGroup, transition)
    TM->>T: captureStartValues() for all target views
    TM->>VTO: addOnPreDrawListener
    App->>VG: modify views (add, remove, change properties)
    Note over VG: Layout pass happens
    VTO->>TM: onPreDraw callback
    TM->>T: captureEndValues() for all target views
    TM->>T: createAnimators() - diff start vs end
    T-->>TM: List of Animator objects
    TM->>TM: runAnimators()
    Note over TM: Animations play on UI thread
```

---
## 14.5 Activity 过渡（Activity Transitions）

### 14.5.1 概述

Activity 过渡（API 21+）将过渡框架（Transition Framework）扩展到 Activity 边界，支持 Activity 或 Fragment 之间的共享元素动画。系统负责协调调用方和被调用方 Activity 之间共享元素状态的捕获和传递。

关键源文件：

- `frameworks/base/core/java/android/app/ActivityOptions.java`（约 2,982 行）
- `frameworks/base/core/java/android/app/ActivityTransitionCoordinator.java`（约 1,122 行）
- `frameworks/base/core/java/android/app/EnterTransitionCoordinator.java`
- `frameworks/base/core/java/android/app/ExitTransitionCoordinator.java`

### 14.5.2 过渡类型

Activity 过渡最多包含四个独立的动画：

```mermaid
graph LR
    subgraph "Calling Activity (Exit)"
        A[Exit Transition] --> B[Shared Element Exit]
    end
    subgraph "Called Activity (Enter)"
        C[Enter Transition] --> D[Shared Element Enter]
    end
    A -.->|coordinates| C
    B -.->|shared state transfer| D
```

| 动画 | 默认值 | 用途 |
|---|---|---|
| 退出过渡（Exit Transition） | null（无动画） | 调用方 Activity 中的非共享视图 |
| 进入过渡（Enter Transition） | null | 被调用方 Activity 中的非共享视图 |
| 共享元素退出（Shared Element Exit） | `ChangeTransform` + `ChangeBounds` | 离开的共享元素 |
| 共享元素进入（Shared Element Enter） | `ChangeTransform` + `ChangeBounds` | 到达的共享元素 |
| 返回过渡（Return Transition） | 进入过渡的反向 | 后退时 |
| 重新进入过渡（Reenter Transition） | 退出过渡的反向 | 返回调用方时 |

### 14.5.3 共享元素协调机制

系统通过一个 `Bundle` 传递共享元素状态，其中包含：

1. 视图名称（`transitionName`）
2. 屏幕位置和尺寸
3. 位图快照（用于跨进程传递）
4. 视图特定的附加数据（例如 `ImageView` 的缩放类型和矩阵）

```mermaid
sequenceDiagram
    participant CallingAct as Calling Activity
    participant WM as WindowManager
    participant CalledAct as Called Activity

    CallingAct->>CallingAct: captureSharedElementState()
    CallingAct->>WM: startActivity with ActivityOptions
    Note over WM: Bundle with shared element state
    WM->>CalledAct: onCreate with shared element bundle
    CalledAct->>CalledAct: postponeEnterTransition()
    Note over CalledAct: Load data, set up views
    CalledAct->>CalledAct: startPostponedEnterTransition()
    CalledAct->>CalledAct: mapSharedElements()
    CalledAct->>CalledAct: Create enter transition animators
    Note over CalledAct: Shared elements animate from<br/>calling position to final position
```

### 14.5.4 共享元素返回动画详解

当用户按下返回键时，共享元素返回动画会反向播放进入动画。系统自动处理此过程，但开发者可以自行定制：

```java
// Override default return shared element transition
getWindow().setSharedElementReturnTransition(
    new TransitionSet()
        .addTransition(new ChangeBounds().setDuration(300))
        .addTransition(new ChangeTransform())
        .addTransition(new ChangeImageTransform())
);
```

返回动画会捕获被调用方 Activity 中共享元素的当前状态，并将其动画化至调用方 Activity 中的位置。这要求调用方 Activity 仍存活（未被销毁），在标准返回导航中通常就是这种情况。

### 14.5.5 过渡与 Fragment 集成

Fragment 使用相同的共享元素机制，但在 Fragment 间的过渡上需要处理额外的复杂性：

```java
Fragment fragmentB = new DetailFragment();
fragmentB.setSharedElementEnterTransition(new ChangeTransform());

getSupportFragmentManager()
    .beginTransaction()
    .addSharedElement(sharedImageView, "hero_image")
    .replace(R.id.container, fragmentB)
    .addToBackStack(null)
    .commit();
```

FragmentManager 与过渡框架协作，在 Fragment 切换前后捕获共享元素状态。

### 14.5.6 ActivityOptions 动画类型

`ActivityOptions` 通过常量定义了多种动画样式（`frameworks/base/core/java/android/app/ActivityOptions.java`，第 506-530 行）。其内部取值是稀疏的——多个中间值目前已废弃——因此不要假定它们是连续的：

| 常量 | 值 | 说明 |
|---|---|---|
| `ANIM_NONE` | 0 | 无动画 |
| `ANIM_CUSTOM` | 1 | 自定义窗口动画资源 |
| `ANIM_SCALE_UP` | 2 | 从矩形区域放大 |
| `ANIM_THUMBNAIL_SCALE_UP` | 3 | 从缩略图放大 |
| `ANIM_THUMBNAIL_SCALE_DOWN` | 4 | 缩小至缩略图 |
| `ANIM_SCENE_TRANSITION` | 5 | 共享元素场景过渡 |
| `ANIM_CLIP_REVEAL` | 11 | 圆形揭露裁剪 |
| `ANIM_OPEN_CROSS_PROFILE_APPS` | 12 | 跨配置文件应用启动 |
| `ANIM_FROM_STYLE` | 14 | 从窗口动画样式 |

### 14.5.7 ActivityTransitionCoordinator

`ActivityTransitionCoordinator`（约 1,122 行）负责管理 Activity 之间共享元素状态的复杂交接。它处理：

1. **视图映射（View mapping）**：匹配 Activity 间的共享元素名称
2. **状态捕获（State capture）**：记录位置、尺寸、可见性及外观
3. **缩略图生成（Thumbnail generation）**：为跨进程传递创建位图快照
4. **动画编排（Animation orchestration）**：协调进入/退出/共享元素的时序

```mermaid
classDiagram
    class ActivityTransitionCoordinator {
        <<abstract>>
        #ArrayList~String~ mAllSharedElementNames
        #ArrayList~View~ mSharedElements
        #ArrayList~String~ mSharedElementNames
        #ViewGroup mDecor
        #boolean mIsReturning
        +getAcceptedNames() ArrayList
        +getMappedNames() ArrayList
    }
    class ExitTransitionCoordinator {
        +startExit()
        +startExit(int, Intent)
        +stop()
    }
    class EnterTransitionCoordinator {
        +viewsReady(ArrayMap)
        +onTriggerEnter()
    }

    ActivityTransitionCoordinator <|-- ExitTransitionCoordinator
    ActivityTransitionCoordinator <|-- EnterTransitionCoordinator
```

### 14.5.8 延迟进入过渡

Activity 可以推迟其进入过渡，直到数据加载完毕：

```java
// In called Activity's onCreate:
postponeEnterTransition();

// After data is loaded and views are ready:
imageView.getViewTreeObserver().addOnPreDrawListener(
    new ViewTreeObserver.OnPreDrawListener() {
        @Override
        public boolean onPreDraw() {
            imageView.getViewTreeObserver().removeOnPreDrawListener(this);
            startPostponedEnterTransition();
            return true;
        }
    });
```

当共享元素依赖异步加载的数据（例如从网络加载的图片）时，此功能至关重要。若不推迟，过渡可能会在错误的位置或尺寸上执行动画。

### 14.5.9 返回和重新进入过渡

当进行返回导航时，过渡可以反向播放或进行自定义：

| 方向 | 被调用方 Activity | 调用方 Activity |
|---|---|---|
| 前进 | 进入过渡 | 退出过渡 |
| 前向共享 | 共享元素进入 | 共享元素退出 |
| 返回 | 返回过渡（默认：进入过渡的反向） | 重新进入过渡（默认：退出过渡的反向） |
| 返回共享 | 共享元素返回（默认：进入过渡的反向） | |

设置显式的返回过渡可实现非对称动画：

```java
// In the called Activity:
getWindow().setReturnTransition(new Slide(Gravity.BOTTOM));
// On back, slides down instead of reversing the enter
```

---
## 14.6 窗口管理器动画

### 14.6.1 概述

`system_server` 中的窗口管理器（Window Manager, WM）负责编排窗口级操作的动画：
应用启动、任务切换、屏幕旋转等。这些动画运行在专用的动画线程上，独立于应用的界面线程。

位于 `frameworks/base/services/core/java/com/android/server/wm/` 的关键源文件：

| 文件 | 行数 | 用途 |
|---|---|---|
| `WindowAnimator.java` | 342 | 逐帧动画调度 |
| `SurfaceAnimator.java` | 640 | 基于牵引（Leash）的表面动画 |
| `SurfaceAnimationRunner.java` | 338 | 无锁动画执行 |
| `WindowAnimationSpec.java` | ~300 | 为表面封装传统的 `Animation` |
| `LocalAnimationAdapter.java` | ~180 | 本地动画的适配器 |
| `AnimationAdapter.java` | ~100 | 动画实现的接口 |
| `WindowStateAnimator.java` | ~800 | 每个窗口的动画状态 |

### 14.6.2 SurfaceAnimator 与牵引模式（Leash Pattern）

`SurfaceAnimator`（640 行）实现了一个关键架构模式：**动画牵引（animation leash）**。它不会直接动画化窗口的表面，而是创建一个临时的父表面（即“牵引”），将窗口的子表面重新绑定到牵引上，再将牵引交给动画系统：

```
// frameworks/base/services/core/java/com/android/server/wm/SurfaceAnimator.java, lines 44-51

/**
 * A class that can run animations on objects that have a set of child surfaces.
 * We do this by reparenting all child surfaces of an object onto a new surface,
 * called the "Leash". The Leash gets attached in the surface hierarchy where
 * the children were attached to. We then hand off the Leash to the component
 * handling the animation, which is specified by the AnimationAdapter.
 */
```

```mermaid
graph TD
    subgraph "Before Animation"
        P1[Parent Surface] --> W1[Window Surface]
        W1 --> C1[Child 1]
        W1 --> C2[Child 2]
    end

    subgraph "During Animation"
        P2[Parent Surface] --> L[Animation Leash]
        L --> W2[Window Surface]
        W2 --> C3[Child 1]
        W2 --> C4[Child 2]
    end

    subgraph "After Animation"
        P3[Parent Surface] --> W3[Window Surface]
        W3 --> C5[Child 1]
        W3 --> C6[Child 2]
    end
```

这种模式可以避免动画干扰窗口内部的表面树。动画完成后，子表面将重新绑定回原来的父表面，牵引也会被销毁。

### 14.6.3 SurfaceAnimationRunner

`SurfaceAnimationRunner`（338 行）在**不持有 WindowManager 锁**的情况下执行动画。这对性能至关重要——WM 锁竞争激烈，若在动画期间持有会导致卡顿（jank）：

```
// frameworks/base/services/core/java/com/android/server/wm/SurfaceAnimationRunner.java, lines 44-47

/**
 * Class to run animations without holding the window manager lock.
 */
class SurfaceAnimationRunner {
    ...
    private final Handler mAnimationThreadHandler = AnimationThread.getHandler();
    private final Handler mSurfaceAnimationHandler = SurfaceAnimationThread.getHandler();
    ...
}
```

它使用 `SfVsyncFrameCallbackProvider` 与 SurfaceFlinger 的 VSYNC 同步（而不是应用的 VSYNC），确保动画按合成器的帧率进行计时。

### 14.6.4 WindowAnimator

`WindowAnimator`（342 行）是逐帧调度的协调者。它安排 Choreographer 回调并管理整体动画状态。在 Android 17 中，逐帧计时由 `Choreographer.VsyncCallback`（`mAnimationVsyncCallback`）驱动；调度状态通过布尔值（`mAnimationFrameCallbackScheduled`）跟踪，而不是存储的 `FrameCallback`：

```
// frameworks/base/services/core/java/com/android/server/wm/WindowAnimator.java, lines 50-72

public class WindowAnimator {
    final WindowManagerService mService;
    final Choreographer.VsyncCallback mAnimationVsyncCallback;
    long mCurrentTime;                       // time of current animation step
    private Choreographer mChoreographer;
    private boolean mAnimationFrameCallbackScheduled;
    ...
}
```

它会在 vsync-app 时刻提交一个回调，该回调随后在 vsync-sf 安排真正的动画滴答，使工作正好落在合成器预期的时间。

### 14.6.5 SurfaceAnimator.startAnimation() 流程

`startAnimation()` 方法（第 166–197 行）协调了牵引创建和动画启动：

```
// SurfaceAnimator.java, lines 166-197

void startAnimation(@NonNull Transaction t, @NonNull AnimationAdapter anim, boolean hidden,
        @AnimationType int type,
        @Nullable OnAnimationFinishedCallback animationFinishedCallback,
        @Nullable Runnable animationCancelledCallback,
        @Nullable AnimationAdapter snapshotAnim) {
    cancelAnimation(t, true /* restarting */, true /* forwardCancel */);
    mAnimation = anim;
    mAnimationType = type;
    mSurfaceAnimationFinishedCallback = animationFinishedCallback;
    mAnimationCancelledCallback = animationCancelledCallback;
    final SurfaceControl surface = mAnimatable.getSurfaceControl();
    if (surface == null) {
        Slog.w(TAG, "Unable to start animation, surface is null or no children.");
        cancelAnimation();
        return;
    }
    if (mLeash == null) {
        mLeash = createAnimationLeash(mAnimatable, surface, t, type,
                mAnimatable.getSurfaceWidth(), mAnimatable.getSurfaceHeight(),
                0 /* x */, 0 /* y */, hidden, mService.mTransactionFactory);
        mAnimatable.onAnimationLeashCreated(t, mLeash);
    }
    mAnimatable.onLeashAnimationStarting(t, mLeash);
    mAnimation.startAnimation(mLeash, t, type, mInnerAnimationFinishedCallback);
    ...
}
```

关键步骤：

1. **取消现有的**：首先取消任何正在运行的动画
2. **空值检查**：如果表面已被销毁，则直接退出
3. **创建牵引**：创建一个新表面，并将原始表面重新绑定到其下
4. **通知可动画对象**：容器有机会调整牵引
5. **启动动画**：`AnimationAdapter` 接管牵引的控制权

### 14.6.6 动画迁移

当窗口在容器之间移动时（例如，在任务栈变更时），动画需要无中断地迁移到新容器。`transferAnimation()`（第 267 行）通过将牵引和动画引用从一个 SurfaceAnimator 移动到另一个来处理此操作。

### 14.6.7 动画类型

SurfaceAnimator 会跟踪动画类型，以便正确实现取消和优先级处理：

| 类型 | 用途 |
|---|---|
| `ANIMATION_TYPE_NONE` | 无动画 |
| `ANIMATION_TYPE_SCREEN_ROTATION` | 屏幕旋转动画 |
| `ANIMATION_TYPE_DIMMER` | 变暗效果淡入/淡出 |
| `ANIMATION_TYPE_RECENTS` | 最近任务动画 |
| `ANIMATION_TYPE_WINDOW_ANIMATION` | 在不动画化 Activity 的情况下对 `WindowState` 进行窗口级动画 |
| `ANIMATION_TYPE_INSETS_CONTROL` | 将牵引交给客户端，以驱动产生内边距的系统窗口 |
| `ANIMATION_TYPE_TOKEN_TRANSFORM` | 非应用窗口令牌的动画（例如，固定旋转变换） |
| `ANIMATION_TYPE_STARTING_REVEAL` | 启动（闪屏）窗口的揭示动画 |
| `ANIMATION_TYPE_PREDICT_BACK` | 窗口容器上的预测性返回手势动画 |
| `ANIMATION_TYPE_ALL` | 所有类型的位掩码 |

### 14.6.8 WM 动画架构

```mermaid
graph TD
    subgraph "System Server"
        WMS[WindowManagerService] --> WA[WindowAnimator]
        WA --> SA[SurfaceAnimator]
        SA --> |creates leash| SAR[SurfaceAnimationRunner]
        SAR --> |ValueAnimator on AnimationThread| AT[AnimationThread]
        AT --> |SurfaceControl.Transaction| SF[SurfaceFlinger]
    end

    subgraph "Animation Types"
        LA[LocalAnimationAdapter] --> |WindowAnimationSpec| SAR
        RA[RemoteAnimationAdapter] --> |cross-process| SAR
    end
```

### 14.6.9 WM 服务端转场（`wm/` 下的 Transition.java）

WM 的 `Transition.java`（与框架中的 `android.transition.Transition` 不同）管理 Shell 转场的服务端状态机。它大约有 4,968 行，跟踪以下内容：

- 参与窗口和任务
- 转场类型（打开、关闭、变更等）
- 就绪状态和同步屏障
- 每个参与者的动画状态

`TransitionController`（大约 2,241 行）管理所有活动转场的生命周期，并与 Shell 进程协调。
## 14.7 Shell 转场动画（Shell Transition Animations）

### 14.7.1 概述

Shell 转场（在 Android 12L 中引入）将转场动画逻辑从 system_server 移出，并转移到 Shell 进程中。这种架构使 SystemUI/Shell 进程能够直接控制窗口的动画方式，从而实现更复杂和可定制化的转场效果。

源码目录：
`frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/transition/`
（19 个文件，约 8,200 行）

### 14.7.2 架构

```mermaid
sequenceDiagram
    participant App as Application
    participant WMCore as WM Core (system_server)
    participant TC as TransitionController
    participant Shell as Shell Process
    participant Trans as Transitions.java
    participant Handler as TransitionHandler
    participant SF as SurfaceFlinger

    App->>WMCore: startActivity / finish / etc
    WMCore->>TC: requestTransition
    TC->>TC: collect participating windows
    TC->>TC: sync window draws
    TC->>Shell: onTransitionReady(TransitionInfo)
    Shell->>Trans: dispatchTransition
    Trans->>Handler: startAnimation(TransitionInfo, SurfaceControl.Transaction)
    Handler->>Handler: create animations
    Handler->>SF: SurfaceControl.Transaction per frame
    Handler->>Trans: onTransitionFinished
    Trans->>WMCore: finishTransition
```

### 14.7.3 Transitions.java

`Transitions.java`（2,355 行）是 Shell 进程中的核心协调者。它通过一个内部的 `TransitionPlayerImpl extends ITransitionPlayer.Stub` 接收来自 WindowManager 核心的转场回调；外部类自身则实现了 `RemoteCallable` 和 Shell 命令处理器接口：

```
// frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/transition/Transitions.java, line 143

public class Transitions implements RemoteCallable<Transitions>,
        ShellCommandHandler.ShellCommandActionHandler {
    ...
    // The Binder entry point is an inner class:
    private class TransitionPlayerImpl extends ITransitionPlayer.Stub { ... }
}
```

它维护着一个有序的 `TransitionHandler`（转场处理器）实现列表，并将每个转场分派给第一个声明能处理该转场的处理器。

### 14.7.4 处理器分派链

```mermaid
graph TD
    T[Transitions.java] --> A{MixedTransitionHandler?}
    A -->|yes| B[MixedTransitionHandler]
    A -->|no| C{KeyguardTransitionHandler?}
    C -->|yes| D[KeyguardTransitionHandler]
    C -->|no| E{PipTransition?}
    E -->|yes| F[PipTransition]
    E -->|no| G{RemoteTransitionHandler?}
    G -->|yes| H[RemoteTransitionHandler]
    G -->|no| I[DefaultTransitionHandler]
```

### 14.7.5 DefaultTransitionHandler

`DefaultTransitionHandler`（1,208 行）处理常见的场景：应用启动、任务切换和 Activity 关闭。它从资源中加载窗口动画，并将其应用到 `SurfaceControl` 牵引对象（leashes）上：

```
// DefaultTransitionHandler.java (imports, lines 19-70)

static imports:
    ANIM_CLIP_REVEAL, ANIM_CUSTOM, ANIM_FROM_STYLE, ANIM_NONE,
    ANIM_OPEN_CROSS_PROFILE_APPS, ANIM_SCALE_UP, ANIM_SCENE_TRANSITION,
    ANIM_THUMBNAIL_SCALE_DOWN, ANIM_THUMBNAIL_SCALE_UP
```

它使用 `TransitionAnimationHelper.loadAttributeAnimation()` 根据转场类型和窗口配置解析正确的窗口动画资源，并构建界面动画。

### 14.7.6 RemoteTransitionHandler

允许第三方启动器和应用通过注册 `RemoteTransition` 对象来提供自定义的转场动画。Shell 将转场信息和表面控件分派给远程进程，由远程进程运行动画并通知完成。

### 14.7.7 MixedTransitionHandler

`MixedTransitionHandler` 处理多种转场类型重叠的情况（例如，画中画 + 应用启动）。它将转场拆分为独立的部分，并将每个部分委托给合适的处理器。

### 14.7.8 转场类型与标志

Shell 处理来自 WindowManager 的以下转场类型：

| 类型常量 | 值 | 描述 |
|---|---|---|
| `TRANSIT_OPEN` | 1 | 应用窗口正在打开 |
| `TRANSIT_CLOSE` | 2 | 应用窗口正在关闭 |
| `TRANSIT_TO_FRONT` | 3 | 已有窗口被移至前台 |
| `TRANSIT_TO_BACK` | 4 | 窗口被发送到后台 |
| `TRANSIT_CHANGE` | 6 | 窗口配置更改（大小调整等） |
| `TRANSIT_KEYGUARD_OCCLUDE` | 8 | 锁屏界面正在被遮挡 |
| `TRANSIT_KEYGUARD_UNOCCLUDE` | 9 | 锁屏界面正在被解除遮挡 |
| `TRANSIT_SLEEP` | 12 | 设备正在进入休眠 |
| `TRANSIT_FIRST_CUSTOM` | 1000 | 自定义转场范围的起始值 |

转场中的每个参与者都携带以下标志：

| 标志 | 用途 |
|---|---|
| `FLAG_IS_WALLPAPER` | 参与者为壁纸 |
| `FLAG_IS_DISPLAY` | 参与者为显示屏 |
| `FLAG_NO_ANIMATION` | 跳过该参与者的动画 |
| `FLAG_TRANSLUCENT` | 参与者为半透明 |
| `FLAG_SHOW_WALLPAPER` | 壁纸应当可见 |
| `FLAG_FILLS_TASK` | 参与者填充其任务区域 |
| `FLAG_IS_BEHIND_STARTING_WINDOW` | 位于启动窗口之后 |
| `FLAG_STARTING_WINDOW_TRANSFER_RECIPIENT` | 作为启动窗口接收方 |
| `FLAG_IN_TASK_WITH_EMBEDDED_ACTIVITY` | 位于包含嵌入式 Activity 的任务中 |
| `FLAG_BACK_GESTURE_ANIMATED` | 正在被返回手势驱动动画 |

### 14.7.9 TransitionAnimationHelper

`TransitionAnimationHelper` 提供了用于加载和配置转场动画的实用方法：

- `loadAttributeAnimation()` -- 根据转场类型从主题属性中加载正确的窗口动画
- `getTransitionBackgroundColorIfSet()` -- 从动画属性中提取背景色
- `isCoveredByOpaqueFullscreenChange()` -- 判断一个更改是否被全屏不透明窗口所隐藏（从而跳过动画）

### 14.7.10 Shell 转场生命周期

```mermaid
stateDiagram-v2
    [*] --> Collecting: requestTransition
    Collecting --> Syncing: all participants identified
    Syncing --> Ready: all surfaces drawn
    Ready --> Dispatched: onTransitionReady sent to Shell
    Dispatched --> Animating: handler.startAnimation
    Animating --> Finishing: animations complete
    Finishing --> Merged: merged with next transition
    Finishing --> Done: finishTransition
    Done --> [*]

    Animating --> Aborted: new transition supersedes
    Aborted --> [*]
```

### 14.7.11 屏幕旋转

`ScreenRotationAnimation` 处理设备旋转这一特殊情况。它会截取旋转前的屏幕状态，并以交叉淡入淡出/旋转的方式将其过渡到旋转后的状态，同时与显示配置变更协调进行。

---
## 14.8 预测性返回动画

### 14.8.1 概述

预测性返回（Predictive Back，Android 13+）提供实时返回手势动画，在用户提交手势之前预览他们将前往何处。Shell 的返回动画系统通过绑定到手势进度的 `SurfaceControl` 事务来驱动这些动画。

源目录：
`frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/back/`
（14 个文件，约 3200 行代码）

### 14.8.2 架构

```mermaid
sequenceDiagram
    participant User as User Gesture
    participant ISM as InputManager
    participant BAC as BackAnimationController
    participant Runner as BackAnimationRunner
    participant Anim as CrossActivityBackAnimation
    participant SF as SurfaceFlinger

    User->>ISM: Edge swipe from left/right
    ISM->>BAC: onBackMotionEvent(progress)
    BAC->>BAC: determine back destination
    BAC->>Runner: onBackStarted(BackEvent)
    loop gesture in progress
        User->>BAC: onBackProgressed(BackEvent)
        BAC->>Anim: onBackProgressed(progress, edge)
        Anim->>SF: SurfaceControl.Transaction (scale, translate)
    end
    alt user commits
        User->>BAC: onBackInvoked
        BAC->>Anim: playCloseAnimation
        Anim->>SF: final animation to completion
    else user cancels
        User->>BAC: onBackCancelled
        BAC->>Anim: playCancelAnimation
        Anim->>SF: animate back to original state
    end
```

### 14.8.3 BackAnimationController

`BackAnimationController` 是中央协调器。它接收来自系统返回手势检测器的运动事件，确定导航目标（跨 Activity、跨任务或应用回调），并分派给相应的动画执行器：

```
// frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/back/BackAnimationController.java

public class BackAnimationController ... {
    ...
}
```

### 14.8.4 动画类型

| 动画类 | 使用场景 |
|---|---|
| `CrossActivityBackAnimation` | 在同一任务内返回 |
| `CrossTaskBackAnimation` | 返回上一个任务 |
| `CustomCrossActivityBackAnimation` | 应用提供自定义返回预览 |
| `DefaultCrossActivityBackAnimation` | 默认跨 Activity 动画 |

### 14.8.5 手势驱动的动画

与在固定时间线上运行的传统动画不同，预测性返回动画是**手势驱动**的：其进度直接与用户手指位置绑定。 `BackEvent` 提供：

- `progress` -- 0.0（开始）到 1.0（已提交）
- `touchX`、`touchY` -- 当前手指位置
- `swipeEdge` -- `EDGE_LEFT` 或 `EDGE_RIGHT`

动画将缩放、平移和圆角半径作为进度的函数进行计算，并在每一帧通过 `SurfaceControl.Transaction` 应用它们。

### 14.8.6 BackAnimationController 状态机

```mermaid
stateDiagram-v2
    [*] --> Idle
    Idle --> GestureStarted: onBackMotionEvent DOWN
    GestureStarted --> Progressing: onBackProgressed
    Progressing --> Progressing: onBackProgressed continuous
    Progressing --> Committed: onBackInvoked
    Progressing --> Cancelled: onBackCancelled
    Committed --> PlayingClose: play close animation
    Cancelled --> PlayingCancel: play cancel animation
    PlayingClose --> TransitionFinished: animation done
    PlayingCancel --> Idle: animation done
    TransitionFinished --> Idle: cleanup
```

### 14.8.7 进度到变换的映射

预测性返回动画使用分段函数将手势进度映射为视觉变换。对于默认跨 Activity 动画：

| 进度 | 缩放 | 平移 X | 圆角半径 |
|---|---|---|---|
| 0.0 | 1.0 | 0 | 0 |
| 0.3 | 0.9 | 成比例 | 增加 |
| 0.6 | 0.85 | 成比例 | 增加 |
| 1.0 | 0.8 | 最大 | 最大 |

动画曲线设计旨在：

1. 以最小的视觉变化开始（边缘附近灵敏度低）
2. 逐渐增加预览效果
3. 提供有关返回目标的清晰视觉反馈

### 14.8.8 返回动画与 Shell 转场的集成

当预测性返回提交时，它会触发一个 Shell 转场。 `TransitionInfo` 上的 `FLAG_BACK_GESTURE_ANIMATED` 标志告知 Shell，此转场是由返回手势发起的，动画应从当前预览状态平滑继续，而不是从头开始。

### 14.8.9 返回动画变换详情

默认跨 Activity 返回动画根据手势进度和手指位置应用以下变换：

```
// Simplified transform calculations

// Scale shrinks the departing activity
float scale = lerp(1.0f, 0.9f, progress);
transaction.setScale(leash, scale, scale);

// Translation follows the finger horizontally
float maxTranslation = displayWidth * 0.05f;
float translationX = (swipeEdge == EDGE_LEFT)
    ? maxTranslation * progress
    : -maxTranslation * progress;
transaction.setPosition(leash, translationX, 0);

// Corner radius increases with progress
float cornerRadius = lerp(0, displayCornerRadius, progress);
transaction.setCornerRadius(leash, cornerRadius);

// The entering activity peeks from behind
float enterScale = lerp(0.85f, 1.0f, progress);
transaction.setScale(enterLeash, enterScale, enterScale);
```

视觉效果是：

1. 当前 Activity 略微缩小并沿滑动方向移动
2. 其角落变成圆角以匹配屏幕圆角
3. 上一个 Activity 从后面探出，从小变大

### 14.8.10 ProgressVelocityTracker

`ProgressVelocityTracker.kt` 跟踪返回手势进度值的速度。此速度用于确定：

- 手势是否为快速轻扫（应立即提交）
- 在提交/取消过程中任何弹性动画的初始速度
- 是否播放提交或取消动画

---
## 14.9 基于物理的动画（Physics-Based Animations）

### 14.9.1 概述

基于物理的动画通过模拟物理力（弹簧（spring）、摩擦力（friction））而非遵循固定的时间曲线来产生更自然的运动。与运行固定时长的 `ValueAnimator` 不同，物理动画会一直运行到模拟系统达到平衡。

源码目录：  
`frameworks/base/core/java/com/android/internal/dynamicanimation/animation/`  
（6 个文件，约 1,750 行）

这是平台自己内部使用的物理动画引擎副本。应用编译所依赖的 API 是 AndroidX 中的 `androidx.dynamicanimation` 库，它作为 Jetpack 产物发布，而非平台源码（在 AOSP 树中仅出现在 `prebuilts/` 下，不是可构建源码）。两者共享相同的设计和类名；这里的平台副本是框架自身 UI 内部使用的。

### 14.9.2 DynamicAnimation 基类

`DynamicAnimation` 是所有物理动画的抽象基类。它向 `AnimationHandler`（与 `ValueAnimator` 相同）注册以获取帧回调：

```
// frameworks/base/core/java/com/android/internal/dynamicanimation/animation/DynamicAnimation.java, lines 43-44

public abstract class DynamicAnimation<T extends DynamicAnimation<T>>
        implements AnimationHandler.AnimationFrameCallback {
```

它为常用 View 属性提供了预定义的 `ViewProperty` 常量：

```
// DynamicAnimation.java, lines 60-70

public static final ViewProperty TRANSLATION_X = new ViewProperty("translationX") {
    @Override
    public void setValue(View view, float value) {
        view.setTranslationX(value);
    }
    @Override
    public Float get(View view) {
        return view.getTranslationX();
    }
};
```

可用的 ViewProperty 常量包括：`TRANSLATION_X`、`TRANSLATION_Y`、`TRANSLATION_Z`、`SCALE_X`、`SCALE_Y`、`ROTATION`、`ROTATION_X`、`ROTATION_Y`、`X`、`Y`、`Z`、`ALPHA`、`SCROLL_X`、`SCROLL_Y`。

### 14.9.3 SpringAnimation

`SpringAnimation` 使用 `SpringForce`（一个阻尼谐振子（damped harmonic oscillator））来驱动运动：

```
// frameworks/base/core/java/com/android/internal/dynamicanimation/animation/SpringAnimation.java, lines 58-63

public final class SpringAnimation extends DynamicAnimation<SpringAnimation> {
    private SpringForce mSpring = null;
    private float mPendingPosition = UNSET;
    private static final float UNSET = Float.MAX_VALUE;
    private boolean mEndRequested = false;
    ...
}
```

用法（来自类 Javadoc）：

```java
// Create a spring animation targeting view's X property
final SpringAnimation anim = new SpringAnimation(view, DynamicAnimation.X, 0)
        .setStartVelocity(5000);
anim.start();

// With custom spring configuration
SpringForce spring = new SpringForce(0)
        .setDampingRatio(SpringForce.DAMPING_RATIO_LOW_BOUNCY)
        .setStiffness(SpringForce.STIFFNESS_LOW);
final SpringAnimation anim2 = new SpringAnimation(view, DynamicAnimation.SCALE_Y)
        .setMinValue(0).setSpring(spring).setStartValue(1);
anim2.start();
```

### 14.9.4 SpringForce

`SpringForce` 用一个阻尼谐振子建模，有两个关键参数：

```
// frameworks/base/core/java/com/android/internal/dynamicanimation/animation/SpringForce.java, lines 35-74

public final class SpringForce implements Force {
    public static final float STIFFNESS_HIGH = 10_000f;
    public static final float STIFFNESS_MEDIUM = 1500f;
    public static final float STIFFNESS_LOW = 200f;
    public static final float STIFFNESS_VERY_LOW = 50f;

    public static final float DAMPING_RATIO_HIGH_BOUNCY = 0.2f;
    public static final float DAMPING_RATIO_MEDIUM_BOUNCY = 0.5f;
    public static final float DAMPING_RATIO_LOW_BOUNCY = 0.75f;
    public static final float DAMPING_RATIO_NO_BOUNCY = 1f;
    ...
}
```

物理模拟使用阻尼谐振子方程：

```
m * x'' + c * x' + k * x = 0
```

其中：

- `k` = 刚度（弹簧常数）
- `c` = 阻尼系数（由阻尼比和固有频率导出）
- `m` = 质量（归一化为 1）

`naturalFreq` 为 `sqrt(stiffness)`，解的形式取决于阻尼比：

| 阻尼比 | 行为 | 解的类型 |
|---|---|---|
| = 0 | 永久振荡 | 无阻尼 |
| < 1 | 超调，振荡 | 欠阻尼 |
| = 1 | 最快返回，无超调 | 临界阻尼 |
| > 1 | 缓慢返回，无超调 | 过阻尼 |

```mermaid
graph LR
    subgraph "Spring Damping Behavior"
        direction TB
        A["Undamped (0.0)"] -.->|"oscillates forever"| X[Position over time]
        B["Under-damped (0.2-0.75)"] -.->|"bouncy"| X
        C["Critically damped (1.0)"] -.->|"fastest settle"| X
        D["Over-damped (>1.0)"] -.->|"slow settle"| X
    end
```

### 14.9.5 FlingAnimation

`FlingAnimation` 模拟一个带有摩擦力的甩动手势。它以初始速度开始，并在摩擦力作用下减速。当速度下降到阈值以下时动画结束。

摩擦力模型使用指数衰减：  
```
velocity(t) = initialVelocity * e^(-friction * t)
position(t) = initialPosition + initialVelocity/friction * (1 - e^(-friction * t))
```

### 14.9.6 SpringForce 内部计算

SpringForce 类会预计算中间值，以便高效进行逐帧计算。初始化取决于阻尼状态：

**欠阻尼**（阻尼比 < 1）：  
```
dampedFreq = naturalFreq * sqrt(1 - dampingRatio^2)
gammaPlus  = -dampingRatio * naturalFreq + dampedFreq * i
gammaMinus = -dampingRatio * naturalFreq - dampedFreq * i
```

在时间 `t` 时的位置和速度通过阻尼谐振子微分方程的精确解解析计算得出。

**临界阻尼**（阻尼比 = 1）：  
```
position(t) = (c1 + c2 * t) * e^(-naturalFreq * t)
velocity(t) = (c2 - naturalFreq * (c1 + c2 * t)) * e^(-naturalFreq * t)
```

**过阻尼**（阻尼比 > 1）：  
```
gammaPlus  = -dampingRatio * naturalFreq + naturalFreq * sqrt(dampingRatio^2 - 1)
gammaMinus = -dampingRatio * naturalFreq - naturalFreq * sqrt(dampingRatio^2 - 1)
```

动画每一帧都会通过比较位置和速度与阈值来检查是否收敛：

```
valueThreshold  = based on the minimum visible change
velocityThreshold = valueThreshold * VELOCITY_THRESHOLD_MULTIPLIER (62.5)
```

`VELOCITY_THRESHOLD_MULTIPLIER`（1000.0 / 16.0 = 62.5）的含义是：如果在当前速度下，要移动一个值阈值所需的距离需要超过一帧（16ms），则认为弹簧已静止。

### 14.9.7 DynamicAnimation 生命周期

```mermaid
stateDiagram-v2
    [*] --> Created
    Created --> Running: start
    Running --> Running: doAnimationFrame each VSYNC
    Running --> Ended: force reaches equilibrium
    Running --> Cancelled: cancel
    Ended --> [*]
    Cancelled --> [*]

    note right of Running
        Each frame:
        1. Get delta time
        2. Ask Force for new value/velocity
        3. Check min/max bounds
        4. Update property on target
        5. Check if at rest
    end note
```

### 14.9.8 FlingAnimation 详细行为

FlingAnimation 使用具有可配置摩擦力的指数衰减模型：

```
position(t) = startPosition + startVelocity / friction * (1 - e^(-friction * t))
velocity(t) = startVelocity * e^(-friction * t)
```

摩擦系数决定了甩动减速的快慢：

| 摩擦值 | 行为 | 典型用途 |
|---|---|---|
| 0.1 | 非常光滑，长甩动 | 冰面效果 |
| 0.5 | 低摩擦 | 平滑滚动列表 |
| 1.0 | 默认 | 标准甩动 |
| 1.5 | 中等摩擦 | 较慢减速 |
| 3.0 | 高摩擦 | 快速停止 |
| 10.0 | 极高摩擦 | 近乎瞬间停止 |

当速度降至最小可见变化阈值（对位置属性约为 1 像素/秒）以下时，动画停止。

FlingAnimation 还支持最小/最大边界。当值达到边界时，动画立即停止（无反弹）。要添加反弹行为，可在甩动到达边界结束时链接一个 `SpringAnimation`：

```java
FlingAnimation fling = new FlingAnimation(view, DynamicAnimation.TRANSLATION_X);
fling.setMinValue(0f);
fling.setMaxValue(maxX);
fling.addEndListener((anim, canceled, value, velocity) -> {
    // If ended at a boundary with remaining velocity, spring back
    if (value <= 0 || value >= maxX) {
        float target = Math.max(0, Math.min(value, maxX));
        new SpringAnimation(view, DynamicAnimation.TRANSLATION_X, target)
            .setStartVelocity(velocity)
            .start();
    }
});
```

### 14.9.9 DynamicAnimation ViewProperty 架构

`ViewProperty` 抽象类提供了一种类型安全、无反射的机制来对 View 属性做动画：

```mermaid
classDiagram
    class FloatProperty~View~ {
        <<abstract>>
        +setValue(View, float)*
        +get(View) Float*
    }
    class ViewProperty {
        <<abstract>>
    }
    class TRANSLATION_X
    class TRANSLATION_Y
    class TRANSLATION_Z
    class SCALE_X
    class SCALE_Y
    class ROTATION
    class ROTATION_X
    class ROTATION_Y
    class ALPHA
    class X
    class Y
    class Z
    class SCROLL_X
    class SCROLL_Y

    FloatProperty <|-- ViewProperty
    ViewProperty <|-- TRANSLATION_X
    ViewProperty <|-- TRANSLATION_Y
    ViewProperty <|-- TRANSLATION_Z
    ViewProperty <|-- SCALE_X
    ViewProperty <|-- SCALE_Y
    ViewProperty <|-- ROTATION
    ViewProperty <|-- ROTATION_X
    ViewProperty <|-- ROTATION_Y
    ViewProperty <|-- ALPHA
    ViewProperty <|-- X
    ViewProperty <|-- Y
    ViewProperty <|-- Z
    ViewProperty <|-- SCROLL_X
    ViewProperty <|-- SCROLL_Y
```

每个属性直接调用对应的 View setter 方法，避免了反射开销：

```java
public static final ViewProperty ALPHA = new ViewProperty("alpha") {
    @Override
    public void setValue(View view, float value) {
        view.setAlpha(value);
    }
    @Override
    public Float get(View view) {
        return view.getAlpha();
    }
};
```

### 14.9.10 Force 接口

`Force` 接口抽象了物理模型，允许实现自定义的力：

```java
public interface Force {
    /**
     * Returns the acceleration at the given position and velocity.
     * @param position current position
     * @param velocity current velocity
     * @return acceleration
     */
    float getAcceleration(float position, float velocity);

    /**
     * Returns whether the animation is at equilibrium.
     * @param value current value
     * @param velocity current velocity
     * @return true if at rest
     */
    boolean isAtEquilibrium(float value, float velocity);
}
```

`SpringForce` 通过实现此接口来提供弹簧动力学。开发者可以通过实现该接口并将其与 `DynamicAnimation` 一起使用，来实现自定义力（例如重力、磁吸效应）。

### 14.9.11 Scroller 和 OverScroller 物理

`Scroller` 和 `OverScroller` 虽然不属于 `DynamicAnimation` 包，但它们实现了所有标准可滚动视图使用的甩动物理。

`OverScroller` 扩展了 `Scroller`，在边缘增加了弹性过度滚动行为。过度滚动效果使用类似弹簧的模型，其位移与边缘处的滚动速度成比例：

```mermaid
graph LR
    subgraph "OverScroller States"
        SCROLL[Scrolling] -->|reach edge with velocity| OVER[Overscroll]
        OVER -->|spring back| SCROLL
        SCROLL -->|fling| FLING[Flinging]
        FLING -->|reach edge| OVER
        FLING -->|decelerate to stop| SCROLL
    end
```

甩动减速模型使用基于样条的插值，比纯指数衰减更精确地近似物理摩擦力。

### 14.9.12 物理动画与 Shell 的集成

Shell 进程大量使用物理动画来实现交互式动画。例如，气泡动画使用弹簧动力学使气泡感觉与用户手指物理相连。

### 14.9.13 Scroller 和 OverScroller

`android.widget` 中的 `Scroller` 和 `OverScroller` 虽然不属于 `DynamicAnimation` 包，但它们提供了基于物理的滚动模型：

- `Scroller` —— 带减速的基本甩动
- `OverScroller` —— 在边界添加弹性过度滚动

`ScrollView`、`ListView`、`RecyclerView` 以及其他可滚动容器均使用它们来实现甩动行为。

---
## 14.10 原生 HWUI 动画

### 14.10.1 概述

HWUI（Hardware UI）提供原生 C++ 动画支持，运行在 **RenderThread** 上，完全独立于 UI 线程。这意味着即使 UI 线程被阻塞（例如，在垃圾回收或重量级布局期间），动画也能持续流畅运行。

`frameworks/base/libs/hwui/` 中的源文件：

| 文件 | 行数 | 用途 |
|---|---|---|
| `Animator.cpp` | ~460 | 基础动画引擎 |
| `Animator.h` | ~280 | 动画类声明 |
| `AnimatorManager.cpp` | ~207 | 每个 RenderNode 的动画管理 |
| `AnimatorManager.h` | ~80 | 管理器声明 |
| `Interpolator.cpp` | ~160 | 原生插值器实现 |
| `AnimationContext.cpp` | ~100 | 帧时序上下文 |
| `PropertyValuesAnimatorSet.cpp` | ~200 | 多属性动画集合 |

### 14.10.2 BaseRenderNodeAnimator

核心的原生动画类管理一个状态机，在 UI 线程（暂存）和 RenderThread（实际动画）之间进行同步：

```cpp
// BaseRenderNodeAnimator 状态
enum class PlayState {
    NotStarted,  // 初始状态
    Running,     // 动画正在执行
    Finished,    // 动画已完成
    Paused,      // 动画已暂停
    Canceled,    // 动画已取消
};
```

### 14.10.3 暂存模式

HWUI 动画使用 **暂存模式（staging pattern）** 将动画状态安全地从 UI 线程传输到 RenderThread：

```mermaid
sequenceDiagram
    participant UI as UI 线程
    participant Stage as 暂存列表
    participant RT as RenderThread

    UI->>Stage: 创建 Animator（暂存）
    UI->>Stage: 配置播放/持续时间/插值器
    Stage->>RT: pushStaging（同步点）
    RT->>RT: animate() 在每一帧上
```

### 14.10.4 PlayState 状态机

```cpp
// PlayState 转换
void BaseRenderNodeAnimator::setPlayState(PlayState state) {
    switch (state) {
        case PlayState::Running:
            if (mPlayState == PlayState::NotStarted ||
                mPlayState == PlayState::Paused) {
                mPlayState = PlayState::Running;
            }
            break;
        // ... 其他转换
    }
}
```

```mermaid
stateDiagram-v2
    [*] --> NotStarted
    NotStarted --> Running: start()
    NotStarted --> Canceled: cancel()
    Running --> Finished: duration 结束
    Running --> Paused: pause()
    Running --> Canceled: cancel()
    Paused --> Running: resume()
    Paused --> Canceled: cancel()
    Finished --> [*]
    Canceled --> [*]
```

### 14.10.5 AnimatorManager

`AnimatorManager`（207 行）管理附加到单个 `RenderNode` 上的所有动画：

```cpp
class AnimatorManager {
public:
    void pushStaging();  // 在同步点调用
    void animate(AnimationContext& context);  // 每帧调用

private:
    std::vector<BaseRenderNodeAnimator*> mAnimators;      // 活跃动画
    std::vector<BaseRenderNodeAnimator*> mStaging;        // 新增动画（来自 UI 线程）
    std::vector<BaseRenderNodeAnimator*> mPendingFinish;  // 待完成动画
    RenderNode* mTarget;
};
```

`pushStaging()` 方法将新的动画器从暂存列表转移到活跃列表，而 `animate()` 则为当前帧推进所有活跃的动画器。

### 14.10.6 Java 端 JNI 桥接

在 Java 端，`RenderNodeAnimator`（约 513 行）包装了原生 HWUI 动画器。针对 `RenderNode` 属性的 View 属性动画（例如 translationX、alpha 等）使用此路径以获得最佳性能：

```java
public class RenderNodeAnimator extends Animator {
    private long mNativePtr;  // 指向原生 BaseRenderNodeAnimator 的指针

    @Override
    public void setupStartValues() { nSetupStartValues(mNativePtr); }

    @Override
    public void start() { nStart(mNativePtr); }

    // JNI 方法
    private static native long nCreateAnimator(int property, float finalValue);
    private static native void nSetDuration(long ptr, long duration);
}
```

### 14.10.7 HWUI animate() 核心循环

`BaseRenderNodeAnimator` 的 `animate()` 方法在 RenderThread 的每一帧计算当前值：

```mermaid
flowchart TD
    A[animate 调用] --> B[计算已用时间]
    B --> C{动画已暂停?}
    C -->|是| D[直接返回]
    C -->|否| E[计算分数 = 已用时间 / 持续时间]
    E --> F{分数 >= 1.0?}
    F -->|否| G[应用插值器]
    F -->|是| H[分数 = 1.0, 状态 = Finished]
    G --> I[计算属性值]
    I --> J[设置 RenderNode 属性]
    H --> I
```

### 14.10.8 HWUI 中的属性类型

HWUI 可以原生地动画化以下 RenderNode 属性：

| 属性 | 类型 | 描述 |
|---|---|---|
| `TRANSLATION_X` | float | 水平平移 |
| `TRANSLATION_Y` | float | 垂直平移 |
| `TRANSLATION_Z` | float | Z 轴平移（高度） |
| `SCALE_X` | float | 水平缩放 |
| `SCALE_Y` | float | 垂直缩放 |
| `ROTATION` | float | Z 轴旋转 |
| `ROTATION_X` | float | X 轴旋转（3D） |
| `ROTATION_Y` | float | Y 轴旋转（3D） |
| `ALPHA` | float | 不透明度 |
| `X` | float | 绝对 X 位置 |
| `Y` | float | 绝对 Y 位置 |
| `Z` | float | 绝对 Z 位置 |

这些属性直接映射到 RenderNode 属性，并在显示列表（display list）重放阶段应用，无需任何 Java 回调。

### 14.10.9 HWUI 插值器（Interpolator）实现

原生插值器基础设施与 Java 完全一致。在 `frameworks/base/libs/hwui/Interpolator.cpp` 中：

| 原生插值器 | Java 等效项 | 公式 |
|---|---|---|
| `AccelerateDecelerateInterpolator` | 相同 | `cos((t+1)*PI)/2 + 0.5` |
| `AccelerateInterpolator` | 相同 | `t^(2*factor)` |
| `DecelerateInterpolator` | 相同 | `1-(1-t)^(2*factor)` |
| `LinearInterpolator` | 相同 | `t` |
| `PathInterpolator` | 相同 | 对路径点进行二分查找 |
| `OvershootInterpolator` | 相同 | 三次方过冲 |
| `AnticipateInterpolator` | 相同 | 预判曲线 |
| `BounceInterpolator` | 相同 | 分段弹跳 |
| `CycleInterpolator` | 相同 | `sin(2*PI*cycles*t)` |
| `LUTInterpolator` | 不适用 | 来自 Java 样本的查找表 |

`LUTInterpolator` 是一种特殊的原生插值器，当 Java 插值器没有原生等效项时使用。在 `pushStaging()` 期间，会以固定间隔对 Java 插值器进行采样，并将生成的查找表（lookup table）用于 RenderThread 动画。

### 14.10.10 PropertyValuesAnimatorSet（原生）

对于 `AnimatedVectorDrawable`，原生的 `PropertyValuesAnimatorSet`（`frameworks/base/libs/hwui/PropertyValuesAnimatorSet.cpp`）提供了一个完整的 C++ 版 AnimatorSet 实现，运行在 RenderThread 上。这使得复杂的多属性 AVD 动画无需任何 Java 回调即可运行。

### 14.10.11 AnimationContext 与帧时序

`AnimationContext` 为原生动画提供帧时序上下文：

```cpp
class AnimationContext {
public:
    nsecs_t frameTimeMs() const { return mFrameTimeMs; }

private:
    nsecs_t mFrameTimeMs;  // 来自 RenderThread VSYNC 的当前帧时间戳（毫秒）
};
```

帧时间来自 RenderThread 的 VSYNC 时间戳，可能与 UI 线程的 Choreographer 时间戳略有差异。这是有意为之——RenderThread 在 UI 线程完成后才处理帧，因此它使用一个稍晚的时间戳。

### 14.10.12 HWUI 动画与显示列表

HWUI 动画修改 `RenderNode` 属性，这些属性在显示列表重放期间应用。修改是 **就地进行的**，无需重新录制显示列表，这使得属性动画极其高效：

```mermaid
sequenceDiagram
    participant App as 应用（UI 线程）
    participant DP as 显示列表录制器
    participant RT as RenderThread
    participant GPU as GPU

    App->>DP: 录制绘制命令（一次性）
    DP->>RT: 提交显示列表
    loop 每一帧
        RT->>RT: animate() 更新属性
        RT->>RT: 重放显示列表（应用属性）
        RT->>GPU: 绘制帧
    end
```

由于动画修改的是属性而非显示列表结构，因此即使 UI 线程从不运行，RenderThread 也能流畅地执行动画。这就是为什么 `view.animate().alpha(0.5f)` 在 GC 暂停期间仍能流畅运行，而调用 `invalidate()` 的自定义 `ValueAnimator` 则会出现卡顿。

### 14.10.13 HWUI 与 Java 动画性能对比

| 方面 | Java（ValueAnimator） | 原生（HWUI） |
|---|---|---|
| 线程 | UI 线程 | RenderThread |
| 能否在 UI 卡顿下存活 | 否 | 能 |
| 属性类型 | 任意 Java 属性 | 仅限 RenderNode 属性 |
| 灵活性 | 高（自定义估值器） | 有限（float 属性） |
| 开销 | 反射、装箱 | 直接设置原生属性 |
| 使用场景 | 复杂、多对象 | 简单 View 属性动画 |

---
## 14.11 可绘制对象（Drawable）与矢量动画

### 14.11.1 动画矢量可绘制对象（AnimatedVectorDrawable）

`AnimatedVectorDrawable`（约1,876行代码）用于对 `VectorDrawable` 的各个属性——路径（paths）、组（groups）和填充（fills）——进行动画处理。从API 25开始，它在**渲染线程（RenderThread）**上运行，以实现无卡顿的性能：

```xml
<animated-vector xmlns:android="http://schemas.android.com/apk/res/android"
    android:drawable="@drawable/vectordrawable">
    <target
        android:name="rotationGroup"
        android:animation="@animator/group_rotation" />
    <target
        android:name="path1"
        android:animation="@animator/path_morph" />
</animated-vector>
```

### 14.11.2 AVD架构

```mermaid
graph TD
    A[AnimatedVectorDrawable] --> B[VectorDrawable]
    A --> C[ObjectAnimator Set]
    
    C --> D[Path Morph Animator]
    C --> E[Group Transform Animator]
    C --> F[Fill Color Animator]
    
    B --> G[VPathRenderer]
    G --> H[VGroup Tree]
    G --> I[VPath List]
    
    D --> J[ComplePath Morphing]
    E --> K[Matrix Transforms]
    F --> L[Color Interpolation]
    
    H --> M[VFullPath]
    M --> N[PathData Nodes]
```

### 14.11.3 VectorDrawable属性

`VectorDrawable`（约2,398行代码）提供了许多可动画处理的属性：

| 属性 | 目标 | 描述 |
|---|---|---|
| `pathData` | 路径 | SVG路径形态渐变 |
| `fillColor` | 路径 | 填充颜色 |
| `fillAlpha` | 路径 | 填充不透明度 |
| `strokeColor` | 路径 | 描边颜色 |
| `strokeAlpha` | 路径 | 描边不透明度 |
| `strokeWidth` | 路径 | 描边宽度 |
| `trimPathStart` | 路径 | 裁剪起始（0-1） |
| `trimPathEnd` | 路径 | 裁剪结束（0-1） |
| `trimPathOffset` | 路径 | 裁剪偏移量 |
| `rotation` | 组 | 组旋转 |
| `pivotX`, `pivotY` | 组 | 旋转中心点 |
| `scaleX`, `scaleY` | 组 | 组缩放 |
| `translateX`, `translateY` | 组 | 组平移 |

### 14.11.4 AVD RenderThread执行路径

从API 25开始，AVD动画通过以下路径在RenderThread上原生执行：

```mermaid
sequenceDiagram
    participant UI as UI线程
    participant RT as 渲染线程（RenderThread）
    participant GPU
    
    UI->>RT: 注册AVD动画
    RT->>RT: 原生动画循环
    
    loop 每帧（16ms）
        RT->>RT: 计算属性值
        RT->>RT: 更新VPath/组状态
        RT->>RT: 准备Canvas命令
        RT->>GPU: 提交绘制调用
        GPU->>GPU: 合成帧
    end
    
    RT->>UI: 动画完成回调
```

其关键优势在于，整个动画循环——包括数值计算、属性更新和绘制——都在RenderThread上完成，每帧都没有Java/JNI开销。

### 14.11.5 AVD中的路径形态渐变

AVD最强大的功能之一是**路径形态渐变（path morphing）**——在两个SVG路径形状之间平滑过渡。这需要：

1. 两个路径必须具有相同数量和类型的路径命令
2. 框架对每个控制点独立插值
3. 结果是在形状之间平滑变形

```xml
<set xmlns:android="http://schemas.android.com/apk/res/android">
    <objectAnimator
        android:propertyName="pathData"
        android:valueFrom="M0,0 L100,0 L100,100 L0,100 Z"
        android:valueTo="M50,0 L100,50 L50,100 L0,50 Z"
        android:duration="300"
        android:valueType="pathType" />
</set>
```

上述动画将一个正方形渐变过渡为菱形。框架使用 `PathParser` 将每个路径分解为点序列，然后在起始位置和结束位置之间对每个点进行线性插值。

### 14.11.6 Trim Path动画

裁剪路径属性（`trimPathStart`、`trimPathEnd`、`trimPathOffset`）可以实现“绘制”效果，即路径仿佛被渐进地画出：

```xml
<objectAnimator
    android:propertyName="trimPathEnd"
    android:valueFrom="0"
    android:valueTo="1"
    android:duration="1000"
    android:interpolator="@android:interpolator/fast_out_slow_in" />
```

结合 `trimPathOffset` 使用，可以创建圆形加载动画和进度指示器。

### 14.11.7 AVD性能特性

| 方面 | API < 25 | API >= 25 |
|---|---|---|
| 线程 | UI线程 | RenderThread |
| 路径形态渐变 | 每帧JNI调用 | 纯原生 |
| 多个AVD | 每个都增加UI负载 | 独立于UI |
| GC期间 | 卡顿 | 流畅 |
| 布局期间 | 卡顿 | 流畅 |
| 复杂度限制 | ~100个路径节点 | ~500个路径节点 |

AVD性能的最佳实践：

1. 保持路径复杂度较低（路径命令越少 = 计算量越少）
2. 优先使用变换（旋转、缩放、平移）而非路径形态渐变
3. 使用裁剪路径实现“绘制”效果，替代路径形态渐变
4. 在矢量编辑器中预先合成复杂形状，而不是对许多简单形状分别动画

### 14.11.8 VectorDrawable渲染管线

```mermaid
graph LR
    A[VectorDrawable] --> B[VectorDrawableState]
    B --> C[VPathRenderer]
    
    C --> D[解析路径数据]
    D --> E[VPath Tree]
    E --> F[VGroup 根节点]
    
    F --> G[子VGroup]
    F --> H[VFullPath]
    
    G --> I[矩阵变换]
    H --> J[路径绘制]
    
    I --> K[Canvas]
    J --> K
    
    K --> L[Skia渲染器]
    L --> M[GPU]
```

### 14.11.9 AnimationDrawable

`AnimationDrawable` 提供简单的逐帧动画，以固定时间间隔显示一系列可绘制对象。每一帧在XML中指定为一个带有持续时间的可绘制对象：

```xml
<animation-list xmlns:android="http://schemas.android.com/apk/res/android"
    android:oneshot="false">
    <item android:drawable="@drawable/frame1" android:duration="50" />
    <item android:drawable="@drawable/frame2" android:duration="50" />
    <item android:drawable="@drawable/frame3" android:duration="50" />
</animation-list>
```

### 14.11.10 AnimatedImageDrawable

`AnimatedImageDrawable`（API 28以上）支持GIF和WebP等动画图像格式。它在工作线程上解码帧，并使用帧回调管理器（Choreographer）进行帧调度，从而在不阻塞UI线程的情况下提供流畅的播放。

---
## 14.12 Choreographer

### 14.12.1 概述

`Choreographer` (1,741 行) 是 Android 中所有 UI 线程工作的核心时间协调器。它从显示子系统接收 VSYNC 信号，并分派有序回调，共同生成每一帧。

源代码：
`frameworks/base/core/java/android/view/Choreographer.java`

### 14.12.2 回调类型与顺序

```
// Choreographer.java, lines 321-363

CALLBACK_INPUT           = 0  // Input event processing
CALLBACK_ANIMATION       = 1  // Animation frame callbacks
CALLBACK_INSETS_ANIMATION = 2 // WindowInsetsAnimation updates
CALLBACK_TRAVERSAL       = 3  // View measure/layout/draw
CALLBACK_COMMIT          = 4  // Post-draw commit
```

```mermaid
graph LR
    V[VSYNC Signal] --> I[INPUT]
    I --> A[ANIMATION]
    A --> IA[INSETS_ANIMATION]
    IA --> T[TRAVERSAL]
    T --> C[COMMIT]
    C --> |next VSYNC| V
```

该顺序确保：

1. 首先处理输入事件（手指位置已更新）
2. 然后运行动画（属性根据新时间更新）
3. 内嵌动画收集合并的内嵌更新
4. 遍历使用新状态执行布局与绘制
5. 提交在丢帧时调整起始时间

### 14.12.3 每线程单例

每个 `Looper` 线程通过 `ThreadLocal` 获取自己的 Choreographer：

```
// Choreographer.java, lines 127-141

private static final ThreadLocal<Choreographer> sThreadInstance =
        new ThreadLocal<Choreographer>() {
    @Override
    protected Choreographer initialValue() {
        Looper looper = Looper.myLooper();
        if (looper == null) {
            throw new IllegalStateException("The current thread must have a looper!");
        }
        Choreographer choreographer = new Choreographer(looper);
        if (looper == Looper.getMainLooper()) {
            sMainInstance = choreographer;
        }
        return choreographer;
    }
};
```

在 Android 17 中，构造函数不再接收 `vsyncSource` 参数（参见 §14.12.4 和 §14.12.11）—— 一个独立的 `sSfThreadInstance` ThreadLocal 提供 SurfaceFlinger 计时的实例。

### 14.12.4 VSYNC 集成

Choreographer 通过 `FrameDisplayEventReceiver` 接收 VSYNC。在 Android 17 中，`[DisplayEventReceiver][Choreographer] Remove vsyncSource and merge instances` 更改从 Choreographer 构造函数和 `FrameDisplayEventReceiver` 中移除了 `vsyncSource` 参数。现在 Choreographer 仅通过可选的 `layerHandle` 来区分（默认 UI 实例不传递任何层句柄；与 SurfaceControl 关联的实例传递其层句柄）：

```
// Choreographer.java, lines 371-388

private Choreographer(Looper looper, long layerHandle) {
    mLooper = looper;
    mHandler = new FrameHandler(looper);
    mDisplayEventReceiver = USE_VSYNC
            ? new FrameDisplayEventReceiver(looper, layerHandle)
            : null;
    mLastFrameTimeNanos = Long.MIN_VALUE;
    mFrameIntervalNanos = (long)(1000000000 / getRefreshRate());
    mCallbackQueues = new CallbackQueue[CALLBACK_LAST + 1];
    for (int i = 0; i <= CALLBACK_LAST; i++) {
        mCallbackQueues[i] = new CallbackQueue();
    }
    ...
}
```

### 14.12.5 帧回调调度

```mermaid
sequenceDiagram
    participant App
    participant Choreo as Choreographer
    participant DEV as DisplayEventReceiver
    participant HW as Display Hardware

    App->>Choreo: postFrameCallback(callback)
    Choreo->>Choreo: addCallbackLocked(ANIMATION, callback)
    Choreo->>DEV: scheduleVsync()
    HW->>DEV: VSYNC signal
    DEV->>Choreo: onVsync(timestampNanos, frameIntervalNanos)
    Choreo->>Choreo: doFrame(frameTimeNanos)
    loop for each callback type (0..4)
        Choreo->>Choreo: doCallbacks(callbackType, frameTimeNanos)
    end
```

### 14.12.6 回调队列

每种回调类型都有自己的 `CallbackQueue`（按到期时间排序的单链表）：

```
// Choreographer.java, postCallbackDelayedInternal (lines 622-644)

private void postCallbackDelayedInternal(int callbackType,
        Object action, Object token, long delayMillis) {
    synchronized (mLock) {
        final long now = SystemClock.uptimeMillis();
        final long dueTime = now + delayMillis;
        mCallbackQueues[callbackType].addCallbackLocked(dueTime, action, token);
        if (dueTime <= now) {
            scheduleFrameLocked(now);
        } else {
            Message msg = mHandler.obtainMessage(MSG_DO_SCHEDULE_CALLBACK, action);
            msg.arg1 = callbackType;
            msg.setAsynchronous(true);
            mHandler.sendMessageAtTime(msg, dueTime);
        }
    }
}
```

### 14.12.7 帧时间与卡顿检测

Choreographer 检测掉帧并记录警告：

```
// Choreographer.java, line 178-179
private static final int SKIPPED_FRAME_WARNING_LIMIT = SystemProperties.getInt(
        "debug.choreographer.skipwarning", 30);
```

著名的日志消息 "Skipped N frames! The application may be doing too much work on its main thread" 源自 `doFrame()` 方法，当帧之间的时间间隔超过 `SKIPPED_FRAME_WARNING_LIMIT * frameInterval` 时触发。

### 14.12.8 缓冲区填充恢复

现代 Choreographer 包含缓冲区填充检测与恢复（`BufferStuffingState`，大约在 244-282 行）。当应用因等待缓冲区释放（表明排队帧过多）而阻塞时，Choreographer 会添加时间偏移以恢复：

```
// Choreographer.java, lines 290-294
public void onWaitForBufferRelease(long durationNanos) {
    if (durationNanos > mLastFrameIntervalNanos / 2) {
        mBufferStuffingState.isStuffed.set(true);
    }
}
```

### 14.12.9 用于卡顿追踪的 FrameInfo

```
// Choreographer.java, line 307
FrameInfo mFrameInfo = new FrameInfo();
```

`FrameInfo` 记录帧处理过程中关键点的时间戳，供卡顿追踪基础设施（Perfetto、HWUI）使用，以测量每帧中时间的消耗位置。

### 14.12.10 doFrame() 方法

核心帧分派方法按顺序处理所有回调类型：

```mermaid
sequenceDiagram
    participant DEV as DisplayEventReceiver
    participant FH as FrameHandler
    participant Choreo as Choreographer

    DEV->>FH: MSG_DO_FRAME
    FH->>Choreo: doFrame(frameTimeNanos)
    Note over Choreo: Check for skipped frames
    Note over Choreo: Log warning if > 30 frames skipped
    Choreo->>Choreo: mFrameInfo.markInputHandlingStart()
    Choreo->>Choreo: doCallbacks(CALLBACK_INPUT)
    Choreo->>Choreo: mFrameInfo.markAnimationsStart()
    Choreo->>Choreo: doCallbacks(CALLBACK_ANIMATION)
    Choreo->>Choreo: mFrameInfo.markInsetAnimationsStart()
    Choreo->>Choreo: doCallbacks(CALLBACK_INSETS_ANIMATION)
    Choreo->>Choreo: mFrameInfo.markPerformTraversalsStart()
    Choreo->>Choreo: doCallbacks(CALLBACK_TRAVERSAL)
    Choreo->>Choreo: doCallbacks(CALLBACK_COMMIT)
```

每次 `doCallbacks()` 调用从队列中提取所有到期时间已过的回调并调用它们。

### 14.12.11 应用与 SurfaceFlinger 计时

在 Android 16 之前，Choreographer 在每个实例上携带了一个显式的 VSYNC 源（`VSYNC_SOURCE_APP` 用于 UI 渲染，`VSYNC_SOURCE_SURFACE_FLINGER` 用于合成器计时工作）。Android 17 **移除了这些常量** 并合并了构造路径：不再有 `vsyncSource` 参数。区分现在存在于 *获取哪个实例*，而非通过某个 VSYNC 枚举：

| 实例 | 访问器 | 用途 |
|---|---|---|
| 应用 Choreographer | `Choreographer.getInstance()` | UI 渲染（默认） |
| SF Choreographer | `Choreographer.getSfInstance()`（现为 `@Deprecated`） | 合成器计时操作 |
| 附加到 SurfaceControl 的实例 | `getInstanceForSurfaceControl(layerHandle, looper)` | 每层计时 |

应用计时的 VSYNC 仍然比 SurfaceFlinger 计时的 VSYNC 稍早触发，以便在合成之前为应用留出渲染时间。`SurfaceAnimationRunner` 通过 `SfVsyncFrameCallbackProvider` 使用 SF 计时的脉冲，将窗口管理器动画与合成器同步。`getSfInstance()` 现已弃用，推荐在与常规 Choreographer 配合使用 vsync ID。

### 14.12.12 帧调度

当发布一个回调时，如果尚未安排 VSYNC，Choreographer 会安排下一个 VSYNC：

```
// Choreographer.java, scheduleFrameLocked (simplified)

private void scheduleFrameLocked(long now) {
    if (!mFrameScheduled) {
        mFrameScheduled = true;
        if (USE_VSYNC) {
            if (isRunningOnLooperThreadLocked()) {
                scheduleVsyncLocked();
            } else {
                // Post message to schedule VSYNC on the correct thread
                Message msg = mHandler.obtainMessage(MSG_DO_SCHEDULE_VSYNC);
                msg.setAsynchronous(true);
                mHandler.sendMessageAtFrontOfQueue(msg);
            }
        } else {
            // Fallback: use delayed message
            final long nextFrameTime = Math.max(
                    mLastFrameTimeNanos / TimeUtils.NANOS_PER_MS + sFrameDelay, now);
            Message msg = mHandler.obtainMessage(MSG_DO_FRAME);
            msg.setAsynchronous(true);
            mHandler.sendMessageAtTime(msg, nextFrameTime);
        }
    }
}
```

关键细节：消息被设置为**异步**，以绕过消息队列上的任何同步屏障，确保 VSYNC 处理永远不会被其他消息延迟。

### 14.12.13 FrameDisplayEventReceiver

`FrameDisplayEventReceiver` 是一个私有内部类，在原生显示事件系统和 Java Choreographer 之间建立桥梁：

```java
// Choreographer.java, lines 1579-1620 (simplified). In Android 17 the
// constructor takes (Looper, long layerHandle) -- the vsyncSource argument
// was removed -- and mLastVsyncEventData is a final field copied into rather
// than reassigned.
private final class FrameDisplayEventReceiver extends DisplayEventReceiver
        implements Runnable {
    private final VsyncEventData mLastVsyncEventData = new VsyncEventData();

    @Override
    public void onVsync(long timestampNanos, long physicalDisplayId,
            int frame, VsyncEventData vsyncEventData) {
        ...
        mTimestampNanos = timestampNanos;
        mFrame = frame;
        mLastVsyncEventData.copyFrom(vsyncEventData);
        Message msg = Message.obtain(mHandler, this);
        msg.setAsynchronous(true);
        mHandler.sendMessageAtTime(msg, timestampNanos / TimeUtils.NANOS_PER_MS);
    }

    @Override
    public void run() {
        doFrame(mTimestampNanos, mFrame, mLastVsyncEventData);
    }
}
```

该接收器是一个 `Runnable`，将自己作为消息发布。消息时间戳与 VSYNC 时间戳匹配，确保帧处理在相对于队列中其他消息的正确时间发生。

### 14.12.14 FPS 除数

针对低 FPS 实验，Choreographer 支持 FPS 除数：

```java
void setFPSDivisor(int divisor) {
    if (divisor <= 0) divisor = 1;
    mFPSDivisor = divisor;
}
```

当 `mFPSDivisor > 1` 时，Choreographer 通过不处理每个 VSYNC 来跳过帧。例如，在 120Hz 显示屏上 `mFPSDivisor = 2` 将导致 60fps 渲染。

### 14.12.15 Choreographer 系统属性

| 属性 | 默认值 | 用途 |
|---|---|---|
| `debug.choreographer.vsync` | true | 启用基于 VSYNC 的计时 |
| `debug.choreographer.frametime` | true | 使用帧时间而非当前时间 |
| `debug.choreographer.skipwarning` | 30 | 警告前跳过的帧数 |

### 14.12.16 VsyncCallback 与 FrameCallback

Choreographer 提供两个回调接口：

```java
// Traditional callback - receives only frame time
public interface FrameCallback {
    void doFrame(long frameTimeNanos);
}

// Enhanced callback - receives full VSYNC event data
public interface VsyncCallback {
    void onVsync(FrameData data);
}
```

`VsyncCallback`（API 33+）提供更丰富的信息，包括 VSYNC ID、首选帧时间线和预期呈现时间。这为可变刷新率显示屏提供更精确的动画计时。

### 14.12.17 预期呈现时间

在具有可变刷新率显示屏的设备上，呈现时间可能不是与 VSYNC 固定的间隔。Choreographer 通过 `FrameData` 公开预期呈现时间，该数据携带渲染开始时间和一组候选帧时间线。每个时间线的值（VSYNC ID、截止时间、预期呈现时间）位于嵌套的 `FrameTimeline` 类中，而 `getPreferredFrameTimeline()` 返回平台首选的时间线：

```java
public static class FrameData {
    public long getFrameTimeNanos();          // when the frame started rendering
    public FrameTimeline[] getFrameTimelines();
    public FrameTimeline getPreferredFrameTimeline();
    ...
}

public static class FrameTimeline {
    public long getVsyncId();
    public long getExpectedPresentationTimeNanos();
    public long getDeadlineNanos();
}
```

动画可以读取首选时间线的预期呈现时间，以预先计算在帧实际出现在屏幕上时将可见的值，而不是动画回调时刻的值。

### 14.12.18 Choreographer 与 AnimationHandler 集成

```mermaid
graph TD
    C[Choreographer] -->|CALLBACK_ANIMATION| AH[AnimationHandler.mFrameCallback]
    AH -->|doAnimationFrame| VA1[ValueAnimator 1]
    AH -->|doAnimationFrame| VA2[ValueAnimator 2]
    AH -->|doAnimationFrame| SA1[SpringAnimation 1]
    AH -->|doAnimationFrame| FA1[FlingAnimation 1]

    C -->|CALLBACK_ANIMATION| FC1[FrameCallback 1 - app registered]
    C -->|CALLBACK_ANIMATION| FC2[FrameCallback 2 - app registered]

    C -->|CALLBACK_TRAVERSAL| VRI[ViewRootImpl.doTraversal]
```

---
## 14.13 专门的 Shell 动画

### 14.13.1 Shell 动画基础设施

Shell 进程通过一致的基础设施管理所有系统级动画。每个子系统（PIP、展开、返回、桌面）都提供动画处理器，与 Shell 的主线程和事务管线集成：

```mermaid
graph TD
    subgraph "Shell Animation Infrastructure"
        ME[Shell Main Executor] --> TC[TransactionPool]
        TC --> TXN[SurfaceControl.Transaction]
        TXN --> SF[SurfaceFlinger]

        ME --> DTH[DefaultTransitionHandler]
        ME --> PIP[PipTransition]
        ME --> BAC[BackAnimationController]
        ME --> UF[UnfoldTransitionHandler]
        ME --> DM[DesktopModeTransitionHandler]
    end

    subgraph "Common Utilities"
        TAH[TransitionAnimationHelper]
        DSA[DefaultSurfaceAnimator]
        WT[WindowThumbnail]
    end

    DTH --> TAH
    DTH --> DSA
    DTH --> WT
```

所有 Shell 动画共享以下内容：

1. **TransactionPool**：可复用的事务对象，避免内存分配
2. **ValueAnimator**：用于计时的标准属性动画
3. **SurfaceControl 操作**：直接在合成器层面的变换
4. **Jank 监控**：与 InteractionJankMonitor 集成

### 14.13.2 画中画（PIP）动画

画中画动画系统处理窗口进入和退出 PIP 叠加层的独特需求：

源码：`frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/pip2/animation/`

关键动画：

- **进入 PIP**：全屏窗口缩小到 PIP 边界，并带有圆角半径
- **退出 PIP**：PIP 窗口扩展回全屏
- **PIP 调整大小**：在 PIP 模式下平滑改变边界
- **PIP 关闭**：渐隐 + 缩小到关闭点

这些动画直接作用于 `SurfaceControl` 事务，以获得流畅的合成器级性能。

### 14.13.3 展开动画

源码：`frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/unfold/animation/`

展开动画处理可折叠设备的过渡：

- **展开**：设备打开时，内容进行缩放和平移
- **折叠**：展开的逆过程
- **半折叠**：内容调整为桌面模式

这些动画使用由铰链角度传感器驱动的 `SurfaceControl` 变换，在用户打开或关闭设备时提供实时的视觉反馈。

### 14.13.4 桌面模式动画

桌面模式（自由窗口）引入了窗口管理动画：

- 带有弹簧吸附效果的窗口拖动和调整大小
- 窗口最小化/最大化过渡
- 窗口平铺动画

### 14.13.5 信箱动画

当显示不支持当前屏幕宽高比的应用时，系统会显示信箱条，并可能在不同的信箱状态之间进行过渡动画。

### 14.13.6 调光器动画

WM 中的 `DimmerAnimationHelper` 在窗口需要其背后的调光层时（例如对话框、分屏分隔条）提供平滑的调光过渡。

### 14.13.7 分屏分隔条动画

当进入或退出分屏模式时，分隔条在其隐藏和可见状态之间进行动画过渡。该动画使用弹簧物理效果来驱动分隔条位置，并使用平滑的透明度过渡来控制可见性。

### 14.13.8 信箱动画详情

信箱动画处理不同信箱状态之间的过渡：

| 状态过渡 | 动画 |
|---|---|
| 无信箱 -> 有信箱 | 条状区域从边缘滑入 |
| 有信箱 -> 无信箱 | 条状区域从边缘滑出 |
| 信箱位置改变 | 平滑的边界过渡 |
| 旋转时信箱变化 | 与新配置的交叉渐变 |

### 14.13.9 应用启动动画

Shell 中的默认应用启动动画通常遵循以下顺序：

```mermaid
sequenceDiagram
    participant L as Launcher Surface
    participant A as App Surface
    participant BG as Background

    Note over L,BG: Transition starts
    L->>L: Alpha: 1.0 -> 0.0 (fade out)
    A->>A: Scale: 0.8 -> 1.0 (scale up)
    A->>A: Alpha: 0.0 -> 1.0 (fade in)
    A->>A: CornerRadius: large -> 0 (square off)
    Note over L,BG: Transition ends
```

该动画可通过应用主题中的窗口动画样式属性进行自定义。自定义启动器可以通过 `RemoteTransition` 提供自己的动画。

### 14.13.10 任务间动画

在任务之间切换时（例如从最近任务），动画会处理：

1. **关闭的任务**：滑出或渐隐并缩小
2. **打开的任务**：滑入或渐显并放大
3. **壁纸**：如果可见，应用视差效果
4. **导航栏**：在应用着色状态和默认状态之间渐变

### 14.13.11 最近任务动画集成

最近任务动画（上滑手势）是一种特殊情况，它让启动器临时控制整个界面层级：

```mermaid
sequenceDiagram
    participant User as User Gesture
    participant SS as System Server
    participant Launcher as Launcher App

    User->>SS: Swipe-up gesture detected
    SS->>Launcher: onAnimationStart(RemoteAnimationTarget[])
    Launcher->>Launcher: Create and run custom animation
    loop gesture in progress
        User->>Launcher: onMotionEvent
        Launcher->>Launcher: Update surface positions/scales
        Launcher->>SS: SurfaceControl.Transaction
    end
    alt user releases to Recents
        Launcher->>Launcher: Animate to Recents overview
    else user releases to Home
        Launcher->>SS: finishRecentsAnimation(toHome)
    else user releases to app
        Launcher->>SS: finishRecentsAnimation(toApp)
    end
```

这让启动器能够完全掌控过渡动画，从而实现自定义的最近任务界面设计。

### 14.13.12 与 SurfaceFlinger 的动画同步

所有 Shell 动画最终都会生成 `SurfaceControl.Transaction` 对象，并由 SurfaceFlinger 原子性地应用。使用的主要事务操作：

| 操作 | 用途 |
|---|---|
| `setPosition(x, y)` | 移动表面 |
| `setScale(sx, sy)` | 缩放表面 |
| `setAlpha(alpha)` | 设置表面透明度 |
| `setMatrix(a, b, c, d)` | 应用 2x2 变换矩阵 |
| `setCornerRadius(r)` | 圆角 |
| `setBackgroundBlurRadius(r)` | 应用背景模糊 |
| `setCrop(rect)` | 裁剪到矩形 |
| `setLayer(z)` | 设置 Z 顺序 |
| `setRelativeLayer(ref, z)` | 相对于另一个表面的 Z 顺序 |
| `reparent(newParent)` | 在表面层级中移动 |
| `show()` / `hide()` | 可见性 |

事务可以同步应用（`apply()`），或推迟到下一个 VSYNC（`setDesiredPresentTime()`）以获得更平滑的计时。
## 14.14 自适应刷新率与帧率提示

Android 17 延续了平台向自适应刷新率（Adaptive Refresh Rate，ARR）显示屏发展的方向，面板的刷新率是根据每一帧选择的，而非固定值。这对动画有直接影响：动画越需要流畅，系统应请求的帧率就越高；相反，缓慢的漂移动画可以以较低的速率运行以节省电量。本次版本中添加或重做的若干 API 让动画代码能够参与这一决策，而不是完全将刷新率交给平台的启发式规则。

### 14.14.1 帧率决策问题

在多刷新率（Multi-Refresh-Rate，MRR）面板上，显示屏在一小组固定速率之间切换（例如 60Hz 和 120Hz）。而在 ARR 面板上，可实现的速率在范围内实质上是连续的，因此问题不再是“60 还是 120？”，而是“什么速率最匹配内容的运动？”以 120Hz 运行缓慢、几乎不动的动画会浪费电量；以 60Hz 运行快速滑动则显得卡顿。

平台已经从视图失效中推断出帧率“类别”，但这种启发式方法无法知道内容实际移动得有多*快*。Android 17 的 API 弥补了这一差距，允许视图（或可绘制对象）告诉框架一个明确的首选速率、一个粗略的类别，或者一个系统可映射到某速率的速度（velocity）值。

```mermaid
graph TD
    subgraph "Inputs the framework can use"
        V["View.setRequestedFrameRate()<br/>(explicit rate or category)"]
        FV["View.setFrameContentVelocity()<br/>(pixels per second)"]
        AIH["AnimatedImageDrawable<br/>frame rate hint (fps)"]
    end
    subgraph "Per-View resolution"
        V --> VP["View.votePreferredFrameRate()"]
        FV --> VP
        VP --> CAT["calculateFrameRateCategory()"]
    end
    CAT --> VRI["ViewRootImpl.votePreferredFrameRate()"]
    AIH --> CB["Drawable.Callback.onFrameRateHint()"]
    VRI --> SF["SurfaceControl / SurfaceFlinger<br/>frame rate selection"]
    CB --> SF
```

### 14.14.2 视图帧率偏好

`View` 公开了一个首选帧率 API（`frameworks/base/core/java/android/view/View.java`，第 35127 行和第 35159 行）：

```java
// Set an explicit rate, or one of the category constants
public void setRequestedFrameRate(float frameRate);
public float getRequestedFrameRate();
```

正值 `frameRate` 表示以 Hz 为单位的明确请求；否则传入以下类别哨兵值之一（大约在 5958-5966 行定义）：

| 常量 | 值 | 含义 |
|---|---|---|
| `REQUESTED_FRAME_RATE_CATEGORY_DEFAULT` | `Float.NaN` | 由框架决定（默认） |
| `REQUESTED_FRAME_RATE_CATEGORY_NO_PREFERENCE` | -1 | 无偏好 |
| `REQUESTED_FRAME_RATE_CATEGORY_LOW` | -2 | 慢速/空闲运动 |
| `REQUESTED_FRAME_RATE_CATEGORY_NORMAL` | -3 | 标准 UI 运动 |
| `REQUESTED_FRAME_RATE_CATEGORY_HIGH` | -4 | 快速/高流畅度运动 |

该偏好存储在 `mPreferredFrameRate` 中，仅当视图持续失效时才有效；它**不会**传播到 `ViewGroup` 的子视图。内部地，`votePreferredFrameRate()` 和 `calculateFrameRateCategory()`（大约在 34954 行和 34909 行）将显式偏好与视图的测量行为相结合，并将结果转发给 `ViewRootImpl.votePreferredFrameRate()`，最终影响 SurfaceControl 帧率投票。这些路径受到 `frameworks/base/core/java/android/view/flags/refresh_rate_flags.aconfig` 中的 `toolkit_set_frame_rate_read_only` 和相关标志的保护。

配套的 velocity API 允许视图报告其内容滚动的速度，以便框架可以从运动而非失效次数中选择速率（`setFrameContentVelocity(float pixelsPerSecond)` / `getFrameContentVelocity()`，大约在 35083 行和 35107 行，由 `view_velocity_api` 标志控制）。

### 14.14.3 显示屏上的速度到速率映射

由于给定运动速度的合适速率取决于面板，Android 17 添加了一个针对每个 `Display` 的查询，用于公开设备的速度到速率曲线（`frameworks/base/core/java/android/view/Display.java`，第 1482 行）：

```java
@NonNull
public List<FrameRateVelocityPoint> getFrameRateVelocityMapping();
```

每个 `FrameRateVelocityPoint`（`frameworks/base/core/java/android/view/FrameRateVelocityPoint.java`）将一个帧率与内容速度配对，当内容速度超过该值时，该帧率便值得采用：

```java
public final class FrameRateVelocityPoint implements Parcelable {
    public float getFramePerSecond();   // the rate
    public float getDpPerSecond();      // velocity threshold, in dp/s
}
```

两个细节使其可以安全地在不同设备上使用：

1. 速度以**dp 每秒**为单位（开发过程中从 pixels-per-second 重命名而来），因此映射与密度无关。
2. 返回的列表是只读的且非空，并且必须在每次 `DisplayListener#onDisplayChanged` 触发时（例如当可折叠设备在其内外屏之间移动内容时，每个屏幕都有自己的映射）**重新查询**。`Display` 对象在 `mCachedFrameRateVelocityMapping` 中缓存该列表，并在显示变化时刷新它。

该映射是动画已知速度（来自投掷、弹簧或滚动）与 App 应通过上述 View API 请求的速率之间的桥梁。

### 14.14.4 AnimatedImageDrawable 帧率提示

动画图像（GIF/WebP）以其自身固有的帧率解码，工具包无法从失效中推断出该帧率。Android 17 允许 `AnimatedImageDrawable` 将该速率推送到其宿主，以便显示屏可以以图像的真实节拍而不是猜测的速率来驱动（`frameworks/base/graphics/java/android/graphics/drawable/AnimatedImageDrawable.java`）。

当 `animated_image_frame_rate_hint` 标志被设置且可绘制对象位于带有 `Looper` 的线程上时，原生代码通过回调报告解码后的 fps，该回调由可绘制对象转发给其 `Callback`：

```java
// AnimatedImageDrawable.java, lines 466-467 and 620-632
if (Flags.animatedImageFrameRateHint() && Looper.myLooper() != null) {
    nSetOnFrameRateHintListener(mState.mNativePtr, new WeakReference<>(this));
}
// ... native -> callOnFrameRateHint -> cb.onFrameRateHint(drawable, fps);
```

接收端是 `Drawable.Callback` 上的一个新的默认方法（`frameworks/base/graphics/java/android/graphics/drawable/Drawable.java`，第 446 行）：

```java
default void onFrameRateHint(@NonNull Drawable source, float fps) {}
```

托管可绘制对象的 `View` 可以实现 `onFrameRateHint()`，将报告的 fps 转换为 `setRequestedFrameRate()` 调用，这样以例如 24fps 播放的动画贴纸就不再强迫面板以更高的速率运行。“必须在 Looper 线程上”这一要求是经过设计的：监听器被分发到宿主的消息循环中，因此在没有 Looper 的工作线程上解码的可绘制对象根本不会注册该提示。

### 14.14.5 RenderThread 与动画时间戳

§14.10 和 §14.6 中讨论的 HWUI 和表面动画路径仍然是实现无卡顿运动的关键，而 Android 17 加强了它们与合成器之间的定时契约。本次版本中的更改将用于计算动画值的精确时间戳传递到 HWUI 和 SurfaceFlinger（16→17 变更集中的“将动画时间传递给 SF”工作），从而使得在 RenderThread 上采样的值与帧实际锁定的时间一致。这在 ARR 面板上最为重要，因为其呈现时间并非 VSYNC 之后的固定间隔：将真实的动画时间戳向前传递，使得合成器可以选择与动画师计算出的运动相匹配的刷新率和呈现时间，而不是去近似它。

对于 App 开发者而言，要旨没有变化，但在 Android 17 中更加明确：为了流畅性优先使用基于 RenderThread 的动画（`ViewPropertyAnimator`、`AnimatedVectorDrawable`），并且当你知道内容移动的速度时，通过帧率和速度 API 将这些信息交给平台，以便自适应显示屏可以仅在运动值得时才消耗电量。
## 14.15 动手实践

### 14.15.1 属性动画（Property Animation）：弹跳球

创建一个简单的属性动画，让一个视图弹跳起来：

```java
// In an Activity
View ball = findViewById(R.id.ball);

// Method 1: ValueAnimator with manual update
ValueAnimator animator = ValueAnimator.ofFloat(0f, 500f);
animator.setDuration(1000);
animator.setInterpolator(new BounceInterpolator());
animator.addUpdateListener(animation -> {
    float value = (float) animation.getAnimatedValue();
    ball.setTranslationY(value);
});
animator.start();

// Method 2: ObjectAnimator (preferred)
ObjectAnimator objectAnimator = ObjectAnimator.ofFloat(
    ball, View.TRANSLATION_Y, 0f, 500f);
objectAnimator.setDuration(1000);
objectAnimator.setInterpolator(new BounceInterpolator());
objectAnimator.start();

// Method 3: ViewPropertyAnimator (most concise)
ball.animate()
    .translationY(500f)
    .setDuration(1000)
    .setInterpolator(new BounceInterpolator())
    .start();
```

### 14.15.2 共享元素 Activity 转场（Shared Element Activity Transition）

在调用的 Activity 中：

```java
// Define shared element
ImageView imageView = findViewById(R.id.shared_image);
imageView.setTransitionName("hero_image");

// Launch with shared element
ActivityOptions options = ActivityOptions.makeSceneTransitionAnimation(
    this, imageView, "hero_image");
startActivity(intent, options.toBundle());
```

在被调用的 Activity 中：

```java
// In onCreate, before setContentView
getWindow().requestFeature(Window.FEATURE_ACTIVITY_TRANSITIONS);
getWindow().setSharedElementEnterTransition(new ChangeImageTransform());

// In layout XML
<ImageView
    android:id="@+id/detail_image"
    android:transitionName="hero_image" />
```

### 14.15.3 用于自然运动的弹性动画（SpringAnimation）

```java
View view = findViewById(R.id.springy_view);

// Create a spring animation on translationY
SpringAnimation springAnim = new SpringAnimation(
    view, DynamicAnimation.TRANSLATION_Y, 0f);

// Configure the spring
SpringForce spring = new SpringForce(0f)
    .setDampingRatio(SpringForce.DAMPING_RATIO_MEDIUM_BOUNCY)
    .setStiffness(SpringForce.STIFFNESS_LOW);
springAnim.setSpring(spring);

// Start with velocity from a fling gesture
springAnim.setStartVelocity(velocityFromFling);
springAnim.start();
```

### 14.15.4 多属性动画集合（AnimatorSet）

```java
View card = findViewById(R.id.card);

ObjectAnimator fadeIn = ObjectAnimator.ofFloat(card, View.ALPHA, 0f, 1f);
ObjectAnimator slideUp = ObjectAnimator.ofFloat(card, View.TRANSLATION_Y, 200f, 0f);
ObjectAnimator scaleX = ObjectAnimator.ofFloat(card, View.SCALE_X, 0.8f, 1f);
ObjectAnimator scaleY = ObjectAnimator.ofFloat(card, View.SCALE_Y, 0.8f, 1f);

AnimatorSet enterSet = new AnimatorSet();
enterSet.playTogether(fadeIn, slideUp, scaleX, scaleY);
enterSet.setDuration(350);
enterSet.setInterpolator(new DecelerateInterpolator());
enterSet.start();
```

### 14.15.5 转场框架（Transition Framework）：场景改变（Scene Change）

```java
ViewGroup sceneRoot = findViewById(R.id.scene_root);

// Create a transition
TransitionSet transition = new TransitionSet();
transition.addTransition(new Fade(Fade.OUT));
transition.addTransition(new ChangeBounds());
transition.addTransition(new Fade(Fade.IN));
transition.setOrdering(TransitionSet.ORDERING_SEQUENTIAL);

// Begin delayed transition (in-place)
TransitionManager.beginDelayedTransition(sceneRoot, transition);

// Now modify the view hierarchy
View viewToMove = findViewById(R.id.movable);
ViewGroup.LayoutParams params = viewToMove.getLayoutParams();
params.width = ViewGroup.LayoutParams.MATCH_PARENT;
viewToMove.setLayoutParams(params);
// The framework automatically captures end values and animates!
```

### 14.15.6 使用 Perfetto 追踪动画

要在 Perfetto 中捕获动画帧时序：

```bash
# Record a Perfetto trace with animation-relevant categories
adb shell perfetto \
    -c - --txt \
    -o /data/misc/perfetto-traces/animation_trace.pb \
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
            atrace_categories: "am"
            atrace_categories: "wm"
            atrace_categories: "anim"
            atrace_categories: "gfx"
            atrace_categories: "input"
            atrace_apps: "your.app.package"
        }
    }
}
duration_ms: 10000
EOF
```

需要检查的关键 Perfetto 轨道（track）：

| 轨道 | 需要观察的内容 |
|---|---|
| `Choreographer#doFrame` | 帧时序、回调耗时 |
| `animator:XXX` | 各个动画器（animator）的更新 |
| `animation` | 动画回调的 Atrace 区间 |
| `RenderThread` | 原生 HWUI 动画时钟脉冲 |
| `SurfaceFlinger` | 合成时序 |

在追踪记录中需要关注的事项：

1. **掉帧**：Choreographer 的 doFrame 轨道出现间隙就意味着有丢失的帧。

2. **长时间动画回调**：如果 ANIMATION 回调阶段耗时超过 2-3 毫秒，请考虑将任务移出 UI 线程。

3. **RenderThread 停顿**：如果 RenderThread 因等待 UI 线程而被阻塞，说明阶段同步（staging sync）出现了瓶颈。

4. **VSYNC 对齐**：动画属性的更新应发生在 ANIMATION 回调中，并在同一帧的 TRAVERSAL 阶段中反映出来。

### 14.15.7 调试动画问题

常用的诊断工具和技巧：

```bash
# Enable animation duration scale via adb
adb shell settings put global animator_duration_scale 10.0  # 10x slowdown

# Reset to normal
adb shell settings put global animator_duration_scale 1.0

# Disable all animations (useful for testing)
adb shell settings put global animator_duration_scale 0
adb shell settings put global window_animation_scale 0
adb shell settings put global transition_animation_scale 0

# Dump running animations
adb shell dumpsys window animator

# Show surface update rectangles
adb shell setprop debug.hwui.show_dirty_regions true
```

### 14.15.8 实践：可绘制矢量动画（AnimatedVectorDrawable）

创建一个会自我绘制出现的对勾动画：

**res/drawable/ic_check.xml**（VectorDrawable）：
```xml
<vector xmlns:android="http://schemas.android.com/apk/res/android"
    android:width="24dp" android:height="24dp"
    android:viewportWidth="24" android:viewportHeight="24">
    <path
        android:name="check"
        android:pathData="M4.8,13.4 L9,17.6 L19.6,7"
        android:strokeColor="#4CAF50"
        android:strokeWidth="2"
        android:strokeLineCap="round"
        android:trimPathEnd="0"/>
</vector>
```

**res/drawable/avd_check.xml**（AnimatedVectorDrawable）：
```xml
<animated-vector xmlns:android="http://schemas.android.com/apk/res/android"
    android:drawable="@drawable/ic_check">
    <target
        android:name="check"
        android:animation="@animator/draw_check"/>
</animated-vector>
```

**res/animator/draw_check.xml**：
```xml
<objectAnimator xmlns:android="http://schemas.android.com/apk/res/android"
    android:propertyName="trimPathEnd"
    android:valueFrom="0"
    android:valueTo="1"
    android:duration="500"
    android:interpolator="@android:interpolator/fast_out_slow_in"/>
```

在代码中：
```java
ImageView imageView = findViewById(R.id.check_image);
imageView.setImageResource(R.drawable.avd_check);
AnimatedVectorDrawable avd = (AnimatedVectorDrawable) imageView.getDrawable();
avd.start();
```

### 14.15.9 为复杂类型自定义估值器（TypeEvaluator）

对于自定义类型，实现 `TypeEvaluator`：

```java
public class PointEvaluator implements TypeEvaluator<Point> {
    @Override
    public Point evaluate(float fraction, Point startValue, Point endValue) {
        return new Point(
            (int)(startValue.x + fraction * (endValue.x - startValue.x)),
            (int)(startValue.y + fraction * (endValue.y - startValue.y))
        );
    }
}

// Usage:
ValueAnimator animator = ValueAnimator.ofObject(
    new PointEvaluator(),
    new Point(0, 0),
    new Point(500, 500));
animator.addUpdateListener(anim -> {
    Point p = (Point) anim.getAnimatedValue();
    view.setX(p.x);
    view.setY(p.y);
});
animator.setDuration(1000);
animator.start();
```

### 14.15.10 关键帧动画（Keyframe Animation）实现复杂时序

创建每一段拥有不同时序的多段动画：

```java
Keyframe kf0 = Keyframe.ofFloat(0f, 0f);
Keyframe kf1 = Keyframe.ofFloat(0.3f, 200f);  // 30% of duration
kf1.setInterpolator(new AccelerateInterpolator());
Keyframe kf2 = Keyframe.ofFloat(0.7f, 150f);  // 70% of duration
kf2.setInterpolator(new DecelerateInterpolator());
Keyframe kf3 = Keyframe.ofFloat(1f, 300f);     // 100% of duration

PropertyValuesHolder pvh = PropertyValuesHolder.ofKeyframe(
    View.TRANSLATION_Y, kf0, kf1, kf2, kf3);
ObjectAnimator animator = ObjectAnimator.ofPropertyValuesHolder(view, pvh);
animator.setDuration(1500);
animator.start();
```

### 14.15.11 从 Dumpsys 读取动画状态

WindowManager 的 dumpsys 提供了动画状态信息：

```bash
# Dump all animation state
adb shell dumpsys window animations

# Dump surface animator state
adb shell dumpsys window surfaces

# Dump transition state
adb shell dumpsys window transitions

# Shell transition state
adb shell dumpsys activity service SystemUIService WMShell
```

需要检查的关键字段：

- `mAnimationLayer` —— 动画牵引层（animation leash）的 Z 序
- `mLeash` —— 用于动画的 SurfaceControl
- `mAnimation` —— 活动中的动画适配器（AnimationAdapter）
- `mPendingAnimations` / `mRunningAnimations` —— 在 SurfaceAnimationRunner 中

### 14.15.12 动画性能最佳实践

1. **对于简单的视图动画，优先使用 `ViewPropertyAnimator` 和 RenderNode 属性**—— 它们运行在 RenderThread 上，并且在 UI 线程发生卡顿（jank）时仍能存活。

2. **避免在更新监听器中分配对象**。`AnimatorUpdateListener` 每一帧都会运行；在其中分配对象会引发 GC 暂停。

3. **使用 `DynamicAnimation` 处理手势驱动的运动**。跟随用户输入时，弹性（spring）和甩掷（fling）动画能产生比固定时长动画器更自然的效果。

4. **当视图被移除时取消动画**。泄漏的动画会浪费 CPU，并且在更新已移除视图时可能导致崩溃。

5. **批量处理属性修改**。作用在同一个视图上的多个 `ObjectAnimator` 实例，可以合并成一个 `ViewPropertyAnimator` 调用或一个 `AnimatorSet`，以减少开销。

6. **使用 Perfetto 进行性能分析**，而非仅靠肉眼观察。一段 60fps 的动画偶尔掉帧肉眼无法察觉，但可以通过追踪记录测量出来。

### 14.15.13 使用 ViewPropertyAnimator 编写简洁的视图动画

`ViewPropertyAnimator` 为常见的 View 动画提供了最简洁的 API。它通过 `view.animate()` 访问，并返回一个构建器：

```java
view.animate()
    .translationX(100f)
    .translationY(200f)
    .scaleX(1.5f)
    .scaleY(1.5f)
    .alpha(0.5f)
    .rotation(45f)
    .setDuration(500)
    .setInterpolator(new OvershootInterpolator())
    .setStartDelay(100)
    .withStartAction(() -> Log.d("Anim", "Started"))
    .withEndAction(() -> Log.d("Anim", "Ended"))
    .start();
```

在底层，`ViewPropertyAnimator` 会创建运行在 RenderThread 上的 `RenderNodeAnimator` 实例，从而为视图属性动画提供最佳性能。

### 14.15.14 使用 SpringAnimation 实现手势驱动动画

实现一个可拖拽并弹回原位的视图：

```java
View draggable = findViewById(R.id.draggable);
float startX = draggable.getX();
float startY = draggable.getY();

SpringAnimation springX = new SpringAnimation(draggable, DynamicAnimation.X, startX);
springX.getSpring()
    .setDampingRatio(SpringForce.DAMPING_RATIO_MEDIUM_BOUNCY)
    .setStiffness(SpringForce.STIFFNESS_MEDIUM);

SpringAnimation springY = new SpringAnimation(draggable, DynamicAnimation.Y, startY);
springY.getSpring()
    .setDampingRatio(SpringForce.DAMPING_RATIO_MEDIUM_BOUNCY)
    .setStiffness(SpringForce.STIFFNESS_MEDIUM);

draggable.setOnTouchListener((v, event) -> {
    switch (event.getAction()) {
        case MotionEvent.ACTION_DOWN:
            springX.cancel();
            springY.cancel();
            break;
        case MotionEvent.ACTION_MOVE:
            v.setX(event.getRawX() - v.getWidth() / 2f);
            v.setY(event.getRawY() - v.getHeight() / 2f);
            break;
        case MotionEvent.ACTION_UP:
            // Calculate velocity from VelocityTracker
            springX.setStartVelocity(velocityX);
            springY.setStartVelocity(velocityY);
            springX.start();
            springY.start();
            break;
    }
    return true;
});
```

### 14.15.15 带有场景的转场框架（Transition Framework with Scenes）

使用 XML 场景构建一个两场景的转场动画：

**res/layout/scene_a.xml**：
```xml
<FrameLayout xmlns:android="http://schemas.android.com/apk/res/android"
    android:id="@+id/scene_root"
    android:layout_width="match_parent"
    android:layout_height="match_parent">

    <View
        android:id="@+id/box"
        android:layout_width="100dp"
        android:layout_height="100dp"
        android:layout_gravity="start|top"
        android:background="#FF4081"
        android:transitionName="box"/>
</FrameLayout>
```

**res/layout/scene_b.xml**：
```xml
<FrameLayout xmlns:android="http://schemas.android.com/apk/res/android"
    android:id="@+id/scene_root"
    android:layout_width="match_parent"
    android:layout_height="match_parent">

    <View
        android:id="@+id/box"
        android:layout_width="200dp"
        android:layout_height="200dp"
        android:layout_gravity="end|bottom"
        android:background="#3F51B5"
        android:transitionName="box"/>
</FrameLayout>
```

在代码中：
```java
ViewGroup sceneRoot = findViewById(R.id.scene_root);
Scene sceneA = Scene.getSceneForLayout(sceneRoot, R.layout.scene_a, this);
Scene sceneB = Scene.getSceneForLayout(sceneRoot, R.layout.scene_b, this);

// Custom transition with arc motion
TransitionSet transition = new TransitionSet();
ChangeBounds changeBounds = new ChangeBounds();
changeBounds.setPathMotion(new ArcMotion());
changeBounds.setDuration(500);
transition.addTransition(changeBounds);
transition.addTransition(new Recolor().setDuration(500));

// Toggle between scenes
boolean isSceneA = true;
button.setOnClickListener(v -> {
    isSceneA = !isSceneA;
    TransitionManager.go(isSceneA ? sceneA : sceneB, transition);
});
```

这将生成一段平滑的动画，其中一个方框沿着弧线路径从左上方移动到右下方，同时改变颜色和大小。

### 14.15.16 用于滚动类似运动的甩掷动画（FlingAnimation）

```java
View card = findViewById(R.id.card);

// Create a fling animation with friction
FlingAnimation fling = new FlingAnimation(card, DynamicAnimation.TRANSLATION_X);
fling.setFriction(1.1f);  // Higher = more friction, slower
fling.setMinValue(-500f);   // Clamp to prevent going off screen
fling.setMaxValue(500f);

// Start from a velocity tracker (e.g., from a gesture)
VelocityTracker tracker = VelocityTracker.obtain();
// ... add motion events ...
tracker.computeCurrentVelocity(1000); // pixels per second
fling.setStartVelocity(tracker.getXVelocity());
fling.start();

// Chain with spring to snap to grid after fling
fling.addEndListener((animation, canceled, value, velocity) -> {
    if (!canceled) {
        float snapTarget = Math.round(value / 100f) * 100f;
        SpringAnimation spring = new SpringAnimation(card,
            DynamicAnimation.TRANSLATION_X, snapTarget);
        spring.setStartVelocity(velocity);
        spring.getSpring()
            .setStiffness(SpringForce.STIFFNESS_MEDIUM)
            .setDampingRatio(SpringForce.DAMPING_RATIO_MEDIUM_BOUNCY);
        spring.start();
    }
});
```

### 14.15.17 自定义插值器（Interpolator）

构建一个结合了缓入（ease-in）与跳动效果的自定义插值器：

```java
public class EaseInBounceInterpolator extends BaseInterpolator
        implements NativeInterpolator {

    @Override
    public float getInterpolation(float t) {
        if (t < 0.6f) {
            // Ease-in for first 60%
            float normalized = t / 0.6f;
            return 0.6f * (normalized * normalized * normalized);
        } else {
            // Bounce for last 40%
            float normalized = (t - 0.6f) / 0.4f;
            float bounce = (float)(Math.sin(normalized * Math.PI * 3) *
                (1f - normalized) * 0.15f);
            return 0.6f + 0.4f * normalized + bounce;
        }
    }

    @Override
    public long createNativeInterpolator() {
        // For HWUI support, would need native implementation
        // For now, fall back to Java-side interpolation
        return 0;
    }
}
```

### 14.15.18 窗口插入区动画（Window Insets Animation）

使用 WindowInsetsAnimation（API 30+）制作键盘出现时的动画效果：

```java
// In Activity or Fragment
view.setWindowInsetsAnimationCallback(
    new WindowInsetsAnimation.Callback(DISPATCH_MODE_STOP) {
        @Override
        public void onPrepare(@NonNull WindowInsetsAnimation animation) {
            // Capture pre-animation state
        }

        @NonNull
        @Override
        public WindowInsets onProgress(@NonNull WindowInsets insets,
                @NonNull List<WindowInsetsAnimation> runningAnimations) {
            // Find the keyboard animation
            for (WindowInsetsAnimation anim : runningAnimations) {
                if ((anim.getTypeMask() & WindowInsets.Type.ime()) != 0) {
                    float progress = anim.getInterpolatedFraction();
                    // Translate view to follow keyboard
                    float offset = insets.getInsets(WindowInsets.Type.ime()).bottom;
                    view.setTranslationY(-offset * progress);
                }
            }
            return insets;
        }

        @Override
        public void onEnd(@NonNull WindowInsetsAnimation animation) {
            // Animation complete, clean up
            view.setTranslationY(0);
        }
    });
```

### 14.15.19 多属性物理动画

串联弹簧动画以实现自然的“橡皮筋”效果：

```java
View bubble = findViewById(R.id.bubble);

// X spring - tracks finger X
SpringAnimation springX = new SpringAnimation(bubble, DynamicAnimation.TRANSLATION_X);
springX.getSpring()
    .setStiffness(SpringForce.STIFFNESS_LOW)
    .setDampingRatio(SpringForce.DAMPING_RATIO_LOW_BOUNCY);

// Y spring - tracks finger Y with different stiffness
SpringAnimation springY = new SpringAnimation(bubble, DynamicAnimation.TRANSLATION_Y);
springY.getSpring()
    .setStiffness(SpringForce.STIFFNESS_VERY_LOW)
    .setDampingRatio(SpringForce.DAMPING_RATIO_LOW_BOUNCY);

// Scale spring - grows on touch
SpringAnimation springScale = new SpringAnimation(bubble, DynamicAnimation.SCALE_X);
springScale.getSpring()
    .setStiffness(SpringForce.STIFFNESS_MEDIUM)
    .setDampingRatio(SpringForce.DAMPING_RATIO_HIGH_BOUNCY);

// Link scale X and Y
springScale.addUpdateListener((anim, value, velocity) -> {
    bubble.setScaleY(value);
});

bubble.setOnTouchListener((v, event) -> {
    switch (event.getAction()) {
        case MotionEvent.ACTION_DOWN:
            springX.animateToFinalPosition(event.getRawX() - v.getWidth() / 2f);
            springY.animateToFinalPosition(event.getRawY() - v.getHeight() / 2f);
            springScale.animateToFinalPosition(1.3f);
            break;
        case MotionEvent.ACTION_MOVE:
            springX.animateToFinalPosition(event.getRawX() - v.getWidth() / 2f);
            springY.animateToFinalPosition(event.getRawY() - v.getHeight() / 2f);
            break;
        case MotionEvent.ACTION_UP:
            springX.animateToFinalPosition(0f);
            springY.animateToFinalPosition(0f);
            springScale.animateToFinalPosition(1.0f);
            break;
    }
    return true;
});
```

### 14.15.20 Perfetto 追踪分析演练

在捕获了包含动画类别的追踪记录后，在 ui.perfetto.dev 中打开它，并寻找以下模式：

**健康的动画帧**：
```
|--- Choreographer#doFrame (16.6ms) ---|
|-- INPUT (0.5ms) --|
|-- ANIMATION (1.2ms) --|
|-- TRAVERSAL (8ms) --|
|-- COMMIT (0.1ms) --|
```

**卡顿的动画帧**：
```
|--- Choreographer#doFrame (45ms) ---|
|-- INPUT (0.5ms) --|
|-- ANIMATION (1.2ms) --|
|-- TRAVERSAL (35ms) --|  <-- Heavy layout causing jank
|-- COMMIT (0.3ms) --|     <-- Start time adjusted
```

**RenderThread 动画（不涉及 UI 线程）**：
```
UI Thread: (idle)
RenderThread:
|-- syncFrameState --|
|-- AnimatorManager.animate (0.2ms) --|
|-- drawRenderNode --|
```

需要追踪的关键指标：

- 帧间隔时间（60Hz 时应为约 16.6ms，120Hz 时应为约 8.3ms）
- ANIMATION 回调耗时（应小于 2ms）
- ANIMATION 回调与帧呈现之间的时间差

---
## 概览

Android 的动画系统跨越四代 Java API、一个原生 RenderThread 引擎以及一个 Shell 进程动画协调器：

| 层级 | 关键类 | 线程 | 范围 |
|---|---|---|---|
| View 动画（View Animation） | `Animation` | UI | 仅视觉变换 |
| 属性动画（Property Animation） | `ValueAnimator`、`ObjectAnimator` | UI | 真实属性更改 |
| 转场框架（Transition Framework） | `Transition`、`TransitionManager` | UI | 场景变更编排 |
| Shell 转场（Shell Transitions） | `Transitions`、`DefaultTransitionHandler` | Shell | 跨窗口 WM 转场 |
| 物理动画（Physics Animation） | `SpringAnimation`、`FlingAnimation` | UI | 力驱动运动 |
| HWUI 动画（HWUI Animation） | `BaseRenderNodeAnimator` | RenderThread | 无卡顿的 RenderNode 属性动画 |
| 预测式返回（Predictive Back） | `BackAnimationController` | Shell | 手势驱动的返回预览 |

Choreographer 将所有环节串联起来，它从显示器接收 VSYNC 信号，并分发有序的回调链（INPUT → ANIMATION → INSETS_ANIMATION → TRAVERSAL → COMMIT），从而生成每一帧。

从 View 动画仅依赖矩阵变换，演进到 Shell 转场系统协调跨窗口动画，反映了 Android 从单窗口手机界面迈向多窗口、可折叠、桌面级计算平台的发展历程。理解每一层的作用与局限性，对于构建流畅、响应迅速的 Android 应用至关重要。

### 历史演进时间线

```mermaid
timeline
    title Android Animation System Evolution
    section API 1-10
        2008 : View Animation AlphaAnimation, TranslateAnimation, etc.
        2009 : LayoutAnimationController
        2010 : AnimationDrawable improvements
    section API 11-20
        2011 : Property Animation ValueAnimator, ObjectAnimator
        2012 : LayoutTransition improvements
        2013 : Transition Framework Scene, TransitionManager
        2014 : Material transitions, shared elements, PathInterpolator
        2014 : HWUI RenderThread animations
    section API 21-30
        2015 : AnimatedVectorDrawable on RenderThread
        2016 : Physics-based animations SpringAnimation, FlingAnimation
        2017 : SurfaceAnimator leash pattern in WM
        2019 : WindowInsetsAnimation
        2020 : WindowManager refactoring
    section API 31+
        2021 : Shell Transitions architecture
        2022 : Predictive Back animations
        2023 : Predictive Back cross-activity/task
        2024 : Enhanced foldable animations, desktop mode
        2025 : Adaptive refresh rate frame rate APIs, animation timestamp to SF
```

### 决策指南：该使用哪种动画 API

```mermaid
flowchart TD
    A[Need to animate] --> B{What are you animating?}
    B -->|View properties| C{Simple or complex?}
    B -->|Arbitrary object properties| D[ObjectAnimator]
    B -->|VectorDrawable paths| E[AnimatedVectorDrawable]
    B -->|View hierarchy changes| F[Transition Framework]
    B -->|Activity/Fragment enter/exit| G[Activity Transitions]
    B -->|Response to gesture| H[SpringAnimation / FlingAnimation]
    B -->|Window-level system animation| I[Shell Transitions]

    C -->|Simple: alpha, translate, scale| J[ViewPropertyAnimator]
    C -->|Complex: multiple properties, timing| K[AnimatorSet]

    J --> L[Runs on RenderThread - best perf]
    D --> M[Runs on UI thread]
    E --> N[Runs on RenderThread API 25+]
    F --> O[Automatic diffing]
    G --> P[Cross-activity coordination]
    H --> Q[No fixed duration - physics based]
    I --> R[Cross-window SurfaceControl]
    K --> M
```

### 动画与无障碍

Android 动画系统在以下几个方面与无障碍服务进行了重要集成：

1. **时长缩放为 0 时禁用所有动画**：当 `animator_duration_scale` 为 0 时，`ValueAnimator.areAnimatorsEnabled()` 返回 false。应用应检查此项并立即跳到最终状态。

2. **减少动画偏好**：从 Android 12 开始，应用可以检测“移除动画”无障碍设置，并相应地调整动画策略。

3. **转场抑制**：转场框架遵循动画缩放设置。当动画被禁用时，转场会瞬间完成。

4. **TalkBack 集成**：屏幕阅读器用户受益于减少动作，因为动画会干扰焦点遍历和内容播报。

最佳实践：

```java
if (!ValueAnimator.areAnimatorsEnabled()) {
    // Skip to final state immediately
    view.setAlpha(1f);
    view.setTranslationX(0f);
} else {
    // Run normal animation
    view.animate().alpha(1f).translationX(0f).start();
}
```

### 线程安全注意事项

动画系统具有特定的线程要求：

| 组件 | 线程要求 |
|---|---|
| ValueAnimator.start() | 必须在 Looper 线程上调用 |
| ObjectAnimator | 与 ValueAnimator 相同；setter 在同一线程上调用 |
| ViewPropertyAnimator | 必须在 UI 线程上调用 |
| RenderThread 动画 | 从 UI 线程发起，在 RenderThread 上运行 |
| SurfaceAnimationRunner | 在 AnimationThread 上运行 |
| Shell 转场 | 在 Shell 主线程上运行 |
| SpringAnimation | 必须在 Looper 线程上调用 |

在非 Looper 线程上尝试启动动画会抛出：
```
AndroidRuntimeException: Animators may only be run on Looper threads
```

### 内存与资源注意事项

动画对象可能持有引用，从而阻止垃圾回收：

1. **AnimatorListener 引用**：监听器对其封闭类持有强引用。可使用 `AnimatorListenerAdapter`（具有空默认实现）以避免强制要求实现所有回调方法。

2. **AnimationHandler 泄漏**：正在运行的动画通过 AnimationHandler 持有强引用。请始终在 `onDestroy()` 或 `onDetachedFromWindow()` 中取消动画。

3. **转场内存**：转场框架会捕获视图状态（包括共享元素可能占用的大量位图）。这些资源在转场完成时释放。

4. **Surface 牵引线清理**：在 WM 中，动画牵引线（leash）是消耗合成器内存的 Surface。`SurfaceAnimator.reset()` 方法在动画完成时释放牵引线。

### 动画测试

动画系统提供了多个测试钩子：

```java
// Speed up all animations for faster test execution
ValueAnimator.setDurationScale(0f);  // Instant completion

// Use custom AnimationHandler for deterministic timing
AnimationHandler testHandler = new AnimationHandler();
testHandler.setProvider(new TestAnimationFrameCallbackProvider());
AnimationHandler.setTestHandler(testHandler);

// Advance animation to specific time
testHandler.doAnimationFrame(targetTimeMs);
```

对于 Espresso UI 测试：
```java
// In test setup
@Before
public void disableAnimations() {
    // These need ADB shell permissions in a real test
    Settings.Global.putFloat(resolver, Settings.Global.WINDOW_ANIMATION_SCALE, 0f);
    Settings.Global.putFloat(resolver, Settings.Global.TRANSITION_ANIMATION_SCALE, 0f);
    Settings.Global.putFloat(resolver, Settings.Global.ANIMATOR_DURATION_SCALE, 0f);
}
```

### 常见动画陷阱

1. **在 onResume() 中启动动画**：这可能导致闪烁，因为视图层级可能尚未完成布局。应改用 `view.post()` 或 `ViewTreeObserver.OnPreDrawListener`。

2. **未在配置变更时取消动画**：持有视图引用的动画若未在 `onPause()` 或类似回调中取消，在屏幕旋转后将崩溃。

3. **过度动画**：同时运行过多动画（>20 个）即使在现代设备上也可能导致掉帧。应使用 `ViewPropertyAnimator` 或 `AnimatorSet` 批量处理属性。

4. **对布局属性执行动画**：对 `width`/`height` 做动画会每帧触发 `requestLayout()`，代价高昂。应优先使用 `scaleX`/`scaleY` 或 `setClipBounds()`。

5. **错误的插值器**：在界面动作中使用 `LinearInterpolator` 会显得机械。大多数 UI 动画应使用 `FastOutSlowInInterpolator`（Material Design 默认值）。

6. **忽略时长缩放**：硬编码的延迟若不遵循 `sDurationScale`，在动画加速时会显得过长，减速时则过短。

### 关键源文件交叉引用

| 章节 | 主要源文件 |
|---|---|
| 14.2 View 动画 | `frameworks/base/core/java/android/view/animation/Animation.java` (1,363 行) |
| | `frameworks/base/core/java/android/view/animation/AnimationSet.java` (552 行) |
| | `frameworks/base/core/java/android/view/animation/PathInterpolator.java` (245 行) |
| 14.3 属性动画 | `frameworks/base/core/java/android/animation/ValueAnimator.java` (1,776 行) |
| | `frameworks/base/core/java/android/animation/ObjectAnimator.java` (1,004 行) |
| | `frameworks/base/core/java/android/animation/AnimatorSet.java` (2,272 行) |
| | `frameworks/base/core/java/android/animation/PropertyValuesHolder.java` (1,729 行) |
| | `frameworks/base/core/java/android/animation/AnimationHandler.java` (515 行) |
| 14.4 转场框架 | `frameworks/base/core/java/android/transition/Transition.java` (2,451 行) |
| | `frameworks/base/core/java/android/transition/TransitionManager.java` (470 行) |
| | `frameworks/base/core/java/android/transition/ChangeBounds.java` (~500 行) |
| | `frameworks/base/core/java/android/transition/Fade.java` (~200 行) |
| 14.6 WM 动画 | `frameworks/base/services/core/java/com/android/server/wm/SurfaceAnimator.java` (640 行) |
| | `frameworks/base/services/core/java/com/android/server/wm/SurfaceAnimationRunner.java` (338 行) |
| | `frameworks/base/services/core/java/com/android/server/wm/WindowAnimator.java` (342 行) |
| 14.7 Shell 转场 | `frameworks/base/libs/WindowManager/Shell/src/.../transition/Transitions.java` (2,355 行) |
| | `frameworks/base/libs/WindowManager/Shell/src/.../transition/DefaultTransitionHandler.java` (1,208 行) |
| 14.8 预测式返回 | `frameworks/base/libs/WindowManager/Shell/src/.../back/BackAnimationController.java` |
| 14.9 物理动画 | `frameworks/base/core/java/com/android/internal/dynamicanimation/animation/SpringAnimation.java` |
| | `frameworks/base/core/java/com/android/internal/dynamicanimation/animation/SpringForce.java` |
| | `frameworks/base/core/java/com/android/internal/dynamicanimation/animation/DynamicAnimation.java` |
| 14.10 HWUI 动画 | `frameworks/base/libs/hwui/Animator.cpp` (~460 行) |
| | `frameworks/base/libs/hwui/AnimatorManager.cpp` (~207 行) |
| 14.11 Drawable 动画 | `frameworks/base/graphics/java/android/graphics/drawable/AnimatedVectorDrawable.java` (~1,876 行) |
| | `frameworks/base/graphics/java/android/graphics/drawable/AnimatedImageDrawable.java` (~681 行) |
| 14.12 Choreographer | `frameworks/base/core/java/android/view/Choreographer.java` (1,741 行) |
| 14.14 自适应刷新率 | `frameworks/base/core/java/android/view/FrameRateVelocityPoint.java` |

### 动画术语表

| 术语 | 定义 |
|---|---|
| **Animator** | 所有属性动画的抽象基类 |
| **Animation** | 视图动画（旧版）的抽象基类 |
| **AnimationHandler** | 每线程的动画帧回调管理器 |
| **AnimatorSet** | 编排多个具有时序依赖关系的动画 |
| **Choreographer** | VSYNC 驱动的回调调度器，用于帧同步工作 |
| **DynamicAnimation** | 基于物理的动画的基类 |
| **Evaluator** | 计算关键帧之间的中间值 |
| **Fraction** | 动画周期内的进度，从 0.0 到 1.0 |
| **Interpolator** | 将线性时间分数映射到非线性分数 |
| **Keyframe** | 动画特定分数处的值 |
| **Leash** | 在 WM 动画期间使用的临时 SurfaceControl 父节点 |
| **PathMotion** | 定义位置动画的运动路径 |
| **Propagation** | 控制转场中交错开始延迟 |
| **PropertyValuesHolder** | 将属性名称与其关键帧和求值器绑定 |
| **RenderNode** | 具有可动画属性的原生绘制容器 |
| **Scene** | 用于转场的视图层级快照 |
| **SpringForce** | 阻尼简谐振动物理模型 |
| **Staging** | HWUI 中将状态从 UI 线程传递给 RenderThread 的模式 |
| **SurfaceControl** | SurfaceFlinger 中合成器表面的句柄 |
| **Transaction** | SurfaceControl 操作的原子批处理 |
| **Transformation** | 视图动画产生的矩阵 + alpha 结果 |
| **Transition** | 检测并动画化场景之间的属性更改 |
| **TransitionInfo** | 描述 Shell 转场中参与的窗口 |
| **VSYNC** | 来自显示器的垂直同步信号 |

### 性能指标

评估动画性能的关键指标：

| 指标 | 目标 | 数据来源 |
|---|---|---|
| 帧时长 | < 16.67ms (60Hz) / < 8.33ms (120Hz) | Perfetto `Choreographer#doFrame` |
| 动画回调时间 | < 2ms | Perfetto `CALLBACK_ANIMATION` |
| 卡顿率 | < 1% 的帧数 | JankTracker / FrameMetrics |
| 表面帧延迟 | < 2 个 VSYNC 周期 | SurfaceFlinger 统计信息 |
| 动画启动延迟 | < 1 帧 | 从 start() 到首个可见帧的时间 |
| 转场时长 | 150-500ms（典型值） | TransitionMetrics |
| 弹簧稳定时间 | < 500ms | SpringForce 阈值穿越 |

### 延伸阅读

如需更深入地探索动画内部机制，可查阅以下其他源文件：

- `frameworks/base/core/java/android/view/ViewPropertyAnimator.java` —— 简洁的 View 动画 API
- `frameworks/base/graphics/java/android/graphics/animation/RenderNodeAnimator.java` —— 通往 HWUI 动画的 JNI 桥接（`android.view.RenderNodeAnimator` 类现在是此类的薄兼容子类）
- `frameworks/base/libs/hwui/Interpolator.h` —— 原生插值器声明
- `frameworks/base/libs/hwui/PropertyValuesAnimatorSet.cpp` —— 用于 AVD 的原生 AnimatorSet
- `frameworks/base/core/java/android/widget/Scroller.java` —— 滚动的 Fling 物理效果
- `frameworks/base/core/java/android/widget/OverScroller.java` —— 带弹性边缘效果的过度滚动
- `frameworks/base/services/core/java/com/android/server/wm/Transition.java` —— WM 服务端转场状态机
- `frameworks/base/services/core/java/com/android/server/wm/TransitionController.java` —— WM 转场生命周期管理器
- `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/transition/TransitionAnimationHelper.java` —— 动画资源加载
- `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/transition/DefaultSurfaceAnimator.java` —— Surface 动画构建器
- `frameworks/base/core/java/android/app/ActivityTransitionCoordinator.java` —— 跨 Activity 共享元素协调
- `frameworks/base/core/java/android/app/ActivityOptions.java` —— Activity 启动动画选项
- `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/back/CrossActivityBackAnimation.kt` —— 预测式返回的跨 Activity 动画
- `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/back/CrossTaskBackAnimation.java` —— 预测式返回的跨任务动画
- `frameworks/base/core/java/com/android/internal/dynamicanimation/animation/FlingAnimation.java` —— Fling 物理实现
- `frameworks/base/core/java/com/android/internal/dynamicanimation/animation/Force.java` —— 自定义物理效果的 Force 接口
- `frameworks/base/core/java/android/animation/Keyframe.java` —— 关键帧动画的时间/值对
- `frameworks/base/core/java/android/animation/KeyframeSet.java` —— 带插值的有序关键帧集合
- `frameworks/base/core/java/android/transition/Visibility.java` —— 出现/消失转场的基类
- `frameworks/base/core/java/android/transition/TransitionSet.java` —— 有序转场分组的容器
- `frameworks/base/core/java/android/transition/Scene.java` —— 用于转场的视图层级快照
- `frameworks/base/core/java/android/view/animation/Transformation.java` —— 矩阵 + alpha 变换结果
- `frameworks/base/core/java/android/view/animation/AnimationUtils.java` —— 动画加载与时序工具
- `frameworks/base/services/core/java/com/android/server/wm/WindowAnimationSpec.java` —— 为 SurfaceControl 包装 View Animation
- `frameworks/base/services/core/java/com/android/server/wm/LocalAnimationAdapter.java` —— WM 本地动画适配器
- `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/transition/MixedTransitionHandler.java` —— 处理重叠转场
- `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/transition/RemoteTransitionHandler.java` —— 将转场委托给外部应用

### 与其他章节的关系

本章与本书涵盖的其他多个主题相关：

- **第 13 章（图形渲染管线）**：HWUI 动画运行在图形章节描述的 RenderThread 上。理解 Display List、RenderNode 和 GPU 管线对于理解为何 RenderThread 动画不会导致卡顿至关重要。

- **第 9 章（Binder IPC）**：Shell 转场使用 Binder 在 system_server（WindowManager）与 Shell 进程之间通信。`ITransitionPlayer` 接口是一个 Binder 接口，`TransitionInfo` 是一个跨进程边界传输的 Parcelable。

- **第 4 章（启动与初始化）**：动画系统在系统服务器启动期间初始化。`WindowManagerService` 在引导过程中创建 `WindowAnimator`、`SurfaceAnimationRunner` 和动画线程。

- **第 5 章（内核）**：VSYNC 信号源于显示硬件驱动，并通过 `DisplayEventReceiver` → `Choreographer` 管线经内核传递至用户空间。

动画系统位于应用框架、系统服务和图形管线的交叉点，使其成为 AOSP 中最具横切性的子系统之一。