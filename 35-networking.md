# 第35章：网络与连接

Android 的网络栈是 AOSP 中最复杂的子系统之一，从高层 Java 框架 API 一直延伸到原生守护进程，并深入 Linux 内核的网络原语。本章将追踪网络数据包的完整路径，剖析管理连接的关键服务与模块，并探讨 Android 如何处理从 Wi-Fi 关联、DNS 解析到 VPN 隧道等各类任务。

---
## 35.1 网络架构概述

### 35.1.1 宏观图景

Android 网络采用分层组织，与经典操作系统模型类似，但增加了针对可模块化、安全性和可更新性的 Android 特定扩展。在最高层，应用使用诸如 `ConnectivityManager` 和 `WifiManager` 之类的 API。这些 API 通过 Binder IPC 与运行在 `system_server` 中的系统服务通信。而这些服务又通过 Netlink 套接字、iptables/nftables 命令以及 BPF 程序与本机守护进程（`netd`、DNS 解析器）和 Linux 内核进行通信。

```mermaid
graph TD
    subgraph "Application Layer"
        APP["Application"]
        CM["ConnectivityManager"]
        WM["WifiManager"]
    end

    subgraph "Framework Layer (system_server)"
        CS["ConnectivityService"]
        WS["WifiService"]
        TS["TetheringService"]
        VS["VpnService"]
    end

    subgraph "Network Providers"
        NA_WIFI["Wi-Fi NetworkAgent"]
        NA_CELL["Cellular NetworkAgent"]
        NA_ETH["Ethernet NetworkAgent"]
        NA_VPN["VPN NetworkAgent"]
    end

    subgraph "Native Layer"
        NETD["netd"]
        DNSR["DnsResolver"]
        WPA["wpa_supplicant"]
    end

    subgraph "Kernel Layer"
        NF["Netfilter / nftables"]
        TC["Traffic Control"]
        BPF["eBPF Programs"]
        NETLINK["Netlink"]
        DRIVER["Network Drivers"]
    end

    APP --> CM
    APP --> WM
    CM -->|Binder| CS
    WM -->|Binder| WS
    CS <-->|Binder| NA_WIFI
    CS <-->|Binder| NA_CELL
    CS <-->|Binder| NA_ETH
    CS <-->|Binder| NA_VPN
    WS --> WPA
    CS -->|Binder| NETD
    CS -->|Binder| DNSR
    NETD --> NF
    NETD --> TC
    NETD --> BPF
    NETD --> NETLINK
    NF --> DRIVER
    TC --> DRIVER
    DRIVER -->|"Physical/Radio"| EXT["External Network"]
```

### 35.1.2 关键组件摘要

| 组件 | 类型 | 位置 | 角色 |
|-----------|------|----------|------|
| ConnectivityService | Java 系统服务 | `packages/modules/Connectivity/service/` | 中央网络管理 |
| NetworkAgent | Java 框架类 | `packages/modules/Connectivity/framework/` | 承载网到 CS 的通信 |
| NetworkFactory | Java 框架类 | `packages/modules/Connectivity/staticlibs/` | 创建 NetworkAgent |
| netd | 本机守护进程（C++） | `system/netd/` | 内核网络配置 |
| DnsResolver | 本机模块（C++） | `packages/modules/DnsResolver/` | DNS 解析，DoT/DoH |
| Wi-Fi Service | Java 系统服务 | `packages/modules/Wifi/service/` | Wi-Fi 管理 |
| NetworkStack | Mainline 模块 | `packages/modules/NetworkStack/` | DHCP，网络验证 |
| Tethering | Mainline 模块 | `packages/modules/Connectivity/Tethering/` | USB/Wi-Fi/BT 网络共享 |

### 35.1.3 Mainline 模块化

从 Android 10（API 29）开始，Google 开始将网络组件提取为可独立更新的 Mainline 模块。这是一个关键性的架构决策：它将关键网络代码与较慢的平台 OTA 节奏解耦，使 Google 能够通过 Play Store 推送安全补丁和功能更新。

关键的网络 Mainline 模块包括：

1. **Connectivity 模块**（`packages/modules/Connectivity/`）：包含 ConnectivityService、网络共享子系统以及相关的框架代码。
2. **NetworkStack 模块**（`packages/modules/NetworkStack/`）：处理 DHCP 客户端、网络验证（强制门户检测）以及 IP 配置。
3. **Wi-Fi 模块**（`packages/modules/Wifi/`）：整个 Wi-Fi 子系统，包括 WifiService、ClientModeImpl 和扫描逻辑。
4. **DnsResolver 模块**（`packages/modules/DnsResolver/`）：支持 DoT 和 DoH 的本机 DNS 解析器。

每个模块以 APEX 包形式发布，提供一个自包含的更新单元，具有自己的版本管理、签名和回滚能力。

Android 17 进一步推进了这一趋势，将本机网络二进制文件直接携带在模块内部，而不是仅放在只读的系统和供应商分区中。本章后面记录的两个例子是 *mainline supplicant*（`/apex/com.android.wifi/bin/wpa_supplicant_mainline`，一个内置于 Wi-Fi APEX 中的 wpa_supplicant 构建，第 35.27 节）以及多代理 PAC 处理程序服务（Connectivity APEX 将其作为 APEX 驻留应用绑定，第 35.26 节）。两者都使 Google 能够通过 Play 系统更新来更新安全敏感的网络代码，而无需 OEM 构建。

### 35.1.4 网络 ID 和路由

Android 中的每个活动网络都被分配一个唯一的 **网络 ID（network ID，netId）**，它是范围在 100–65535 的整数。该 ID 是基础：它将路由、DNS 配置、iptables 规则和套接字绑定联系在一起。当应用打开套接字时，内核使用 netId（通过套接字上的 `fwmark` 应用）来选择正确的路由表。

来自 `system/netd/server/NetworkController.cpp`：

```cpp
// Keep these in sync with ConnectivityService.java.
const unsigned MIN_NET_ID = 100;
const unsigned MAX_NET_ID = 65535;
```

框架通过 `NetIdManager` 管理 netId 分配：

```
// Source: packages/modules/Connectivity/service/src/com/android/server/NetIdManager.java
```

### 35.1.5 数据路径：从应用到网络

当应用发送数据时，会发生以下序列：

```mermaid
sequenceDiagram
    participant App as Application
    participant Socket as Socket Layer
    participant Kernel as Linux Kernel
    participant BPF as eBPF Programs
    participant NF as Netfilter
    participant Driver as Network Driver

    App->>Socket: write(fd, data)
    Socket->>Kernel: Socket marked with fwmark (netId + permission)
    Kernel->>BPF: Evaluate cgroup/eBPF programs
    Note over BPF: UID-based traffic accounting<br/>Bandwidth metering<br/>Firewall rules
    BPF->>NF: Pass to iptables chains
    Note over NF: bw_OUTPUT (bandwidth)<br/>fw_OUTPUT (firewall)<br/>NAT (tethering)
    NF->>Kernel: Route lookup via netId routing table
    Kernel->>Driver: Transmit packet
    Driver-->>App: (async) Completion
```

`fwmark` 机制是 Android 按网络路由的核心。每个套接字都带有一个 32 位标记，其位布局由 `system/netd/include/Fwmark.h` 中的 `Fwmark` 联合体定义：

- 网络 ID（位 0–15）
- 网络是否被显式选择（位 16）
- 套接字是否受 VPN 保护（位 17）
- 权限位（位 18–19）

netd 中的 `FwmarkServer` 负责应用这些标记。它是一个基于 UNIX 域套接字的 `SocketListener`：客户端向它传递一个套接字文件描述符，它通过 `setsockopt(SOL_SOCKET, SO_MARK, ...)` 将计算出的标记标记到该套接字上（它不是 BPF 程序或 cgroup 钩子）：

```cpp
// Source: system/netd/server/FwmarkServer.cpp:314-319
    fwmark.permission = permission;

    if (setsockopt(*socketFd, SOL_SOCKET, SO_MARK, &fwmark.intValue,
                   sizeof(fwmark.intValue)) == -1) {
        return -errno;
    }
```

---
## 35.2 连接服务（ConnectivityService）

### 35.2.1 概述

`ConnectivityService` 是 Android 网络的中枢神经系统。它由 16,000+ 行 Java 代码组成，是 `system_server` 中最大且最关键的服務之一。它负责管理所有网络的生命周期、满足应用网络请求、处理网络评分与选择，并协调原生守护进程进行路由和 DNS 配置。

**源文件：**
`packages/modules/Connectivity/service/src/com/android/server/ConnectivityService.java`

```java
// Source: packages/modules/Connectivity/service/src/com/android/server/ConnectivityService.java
@TargetApi(Build.VERSION_CODES.S)
public class ConnectivityService extends IConnectivityManager.Stub
        implements BroadcastReceiveHelper.Delegate {
    private static final String TAG = ConnectivityService.class.getSimpleName();
    // ...

    // Default URL for captive portal detection
    private static final String DEFAULT_CAPTIVE_PORTAL_HTTP_URL =
            "http://connectivitycheck.gstatic.com/generate_204";

    // How long to wait before switching back to a radio's default network
    private static final int RESTORE_DEFAULT_NETWORK_DELAY = 1 * 60 * 1000;

    // Default to 30s linger time-out, and 5s for nascent network
    private static final String LINGER_DELAY_PROPERTY = "persist.netmon.linger";
    private static final int DEFAULT_LINGER_DELAY_MS = 30_000;
    private static final int DEFAULT_NASCENT_DELAY_MS = 5_000;

    // The maximum number of network requests allowed per uid
    static final int MAX_NETWORK_REQUESTS_PER_UID = 100;
    // ...
}
```

### 35.2.2 处理器线程模型（Handler Thread Model）

ConnectivityService 几乎所有工作都在一个单独的处理器线程上处理。这是有意为之：单线程模型消除了在跟踪网络、请求和回调的众多数据结构上进行复杂加锁的需求。消息通过内部的 `InternalHandler` 分发，处理以下事件：

- 网络代理（NetworkAgent）注册与注销
- 网络能力变化
- 链路属性更新
- 网络评分变化
- 来自网络监视器（NetworkMonitor）的验证结果
- 应用网络请求与回调

```mermaid
graph LR
    subgraph "External Threads"
        BINDER["Binder Threads<br/>(App requests)"]
        AGENTS["NetworkAgent<br/>Messages"]
        MONITOR["NetworkMonitor<br/>Callbacks"]
    end

    subgraph "ConnectivityService Handler Thread"
        HANDLER["InternalHandler"]
        REMATCH["rematchAllNetworksAndRequests()"]
        NOTIFY["notifyNetworkCallbacks()"]
        NETD_CMD["Configure netd"]
    end

    BINDER -->|"post to handler"| HANDLER
    AGENTS -->|"post to handler"| HANDLER
    MONITOR -->|"post to handler"| HANDLER
    HANDLER --> REMATCH
    HANDLER --> NOTIFY
    HANDLER --> NETD_CMD
```

### 35.2.3 网络代理（NetworkAgent）

`NetworkAgent` 是网络传输（Wi-Fi、蜂窝、以太网、VPN）与 ConnectivityService 之间的桥梁。每个活跃网络连接都由一个 NetworkAgent 实例唯一表示。该代理通过异步消息通道与 ConnectivityService 双向通信。

**源文件：**
`packages/modules/Connectivity/framework/src/android/net/NetworkAgent.java`

```java
// Source: packages/modules/Connectivity/framework/src/android/net/NetworkAgent.java
@SystemApi
public abstract class NetworkAgent {
    @Nullable
    private volatile Network mNetwork;

    @Nullable
    private volatile INetworkAgentRegistry mRegistry;

    private final Handler mHandler;

    public static final int MIN_LINGER_TIMER_MS = 2000;

    // Message constants for communication with ConnectivityService
    public static final int CMD_SUSPECT_BAD = BASE;
    public static final int EVENT_NETWORK_INFO_CHANGED = BASE + 1;
    public static final int EVENT_NETWORK_CAPABILITIES_CHANGED = BASE + 2;
    public static final int EVENT_NETWORK_PROPERTIES_CHANGED = BASE + 3;
    public static final int EVENT_NETWORK_SCORE_CHANGED = BASE + 4;
    public static final int CMD_REPORT_NETWORK_STATUS = BASE + 7;
    public static final int CMD_START_SOCKET_KEEPALIVE = BASE + 11;
    public static final int CMD_STOP_SOCKET_KEEPALIVE = BASE + 12;
    // ...
}
```

NetworkAgent 的生命周期如下：

```mermaid
stateDiagram-v2
    [*] --> Created: new NetworkAgent
    Created --> Registered: register
    Registered --> Connecting: Agent sends capabilities
    Connecting --> Connected: markConnected
    Connected --> Connected: Update caps/LP/score
    Connected --> Lingering: No more requests
    Lingering --> Connected: New request matches
    Lingering --> Disconnected: Linger timeout
    Connected --> Disconnected: unregister
    Disconnected --> [*]
```

**传输必须实现的关键方法：**

| 方法 | 调用时机 | 目的 |
|--------|-----------|---------|
| `onNetworkUnwanted()` | ConnectivityService 不再需要该网络 | 传输应断开连接 |
| `onBandwidthUpdateRequested()` | ConnectivityService 需要更新吞吐量 | 传输应刷新数据 |
| `onValidationStatus()` | 网络已验证或验证失败 | 传输可调整行为 |
| `onSignalStrengthThresholdsUpdated()` | 信号强度阈值发生变化 | 调整信号监控 |
| `onStartSocketKeepalive()` | 应用请求保持连接 | 尽可能卸载到硬件 |
| `onStopSocketKeepalive()` | 不再需要保持连接 | 停止硬件卸载 |
| `onSaveAcceptUnvalidated()` | 用户接受未经验证的网络 | 记住偏好 |

### 35.2.4 网络工厂（NetworkFactory）

`NetworkAgent` 表示一个活跃的网络，而 `NetworkFactory` 则表示创建网络的「能力」。每个传输向 ConnectivityService 注册一个工厂，声明它能够提供何种网络。

**源文件：**
`packages/modules/Connectivity/staticlibs/device/android/net/NetworkFactory.java`

```java
// Source: packages/modules/Connectivity/staticlibs/device/android/net/NetworkFactory.java
public class NetworkFactory {
    static final boolean DBG = true;

    final NetworkFactoryShim mImpl;

    public NetworkFactory(Looper looper, Context context, String logTag,
            @Nullable final NetworkCapabilities filter) {
        LOG_TAG = logTag;
        if (isAtLeastS()) {
            mImpl = new NetworkFactoryImpl(this, looper, context, filter);
        } else {
            mImpl = new NetworkFactoryLegacyImpl(this, looper, context, filter);
        }
    }

    public static final int CMD_REQUEST_NETWORK = 1;
    public static final int CMD_CANCEL_REQUEST = 2;
    // ...
}
```

当应用提交 `NetworkRequest` 时，ConnectivityService 会评估所有已注册的工厂。如果某个工厂声明的能力与请求匹配，ConnectivityService 会向该工厂发送 `CMD_REQUEST_NETWORK` 消息。工厂随后决定是建立一个新网络（创建 NetworkAgent）还是忽略该请求。

```mermaid
sequenceDiagram
    participant App as Application
    participant CS as ConnectivityService
    participant WF as WifiNetworkFactory
    participant CF as CellularNetworkFactory
    participant WA as Wi-Fi NetworkAgent

    App->>CS: requestNetwork(request)
    CS->>WF: CMD_REQUEST_NETWORK
    CS->>CF: CMD_REQUEST_NETWORK
    WF->>WA: Create and register agent
    WA->>CS: register()
    CS->>CS: rematchAllNetworksAndRequests()
    CS->>App: onAvailable(network)
```

### 35.2.5 网络请求（NetworkRequest）与网络能力（NetworkCapabilities）

应用通过 `NetworkRequest` 对象表达其网络需求，该对象封装了 `NetworkCapabilities` 约束。

**源文件：**
`packages/modules/Connectivity/framework/src/android/net/NetworkRequest.java`

一个 `NetworkRequest` 指定：

- **必需能力（Required capabilities）**：网络必须提供的能力（例如 `NET_CAPABILITY_INTERNET`）
- **禁止能力（Forbidden capabilities）**：网络不得具有的能力（例如禁止 `NET_CAPABILITY_NOT_METERED` 表示允许按流量计费）
- **传输类型（Transport types）**：可接受的承载类型（Wi-Fi、蜂窝等）
- **网络指定器（Network specifier）**：用于定位特定网络（例如某个 Wi-Fi SSID）

`NetworkCapabilities` 是系统中信息最丰富的描述符，编码了网络的数十个属性：

**源文件：**
`packages/modules/Connectivity/framework/src/android/net/NetworkCapabilities.java`

关键能力常量包括：

| 能力 | 含义 |
|-----------|-------------|
| `NET_CAPABILITY_INTERNET` | 网络具有常规互联网访问 |
| `NET_CAPABILITY_VALIDATED` | 系统确认具备互联网连接 |
| `NET_CAPABILITY_NOT_METERED` | 网络不按流量计费 |
| `NET_CAPABILITY_NOT_VPN` | 网络不是 VPN |
| `NET_CAPABILITY_NOT_ROAMING` | 不在漫游网络上 |
| `NET_CAPABILITY_NOT_CONGESTED` | 网络未拥塞 |
| `NET_CAPABILITY_NOT_SUSPENDED` | 网络未被挂起 |
| `NET_CAPABILITY_CAPTIVE_PORTAL` | 位于强制门户后方 |
| `NET_CAPABILITY_PARTIAL_CONNECTIVITY` | 连接受限 |
| `NET_CAPABILITY_MMS` | 支持彩信 |
| `NET_CAPABILITY_ENTERPRISE` | 企业网络 |
| `NET_CAPABILITY_LOCAL_NETWORK` | 本地网络（例如 Thread） |

传输类型包括：

| 传输类型 | 描述 |
|-----------|-------------|
| `TRANSPORT_CELLULAR` | 移动数据（LTE、5G） |
| `TRANSPORT_WIFI` | Wi-Fi |
| `TRANSPORT_BLUETOOTH` | 蓝牙 PAN |
| `TRANSPORT_ETHERNET` | 有线以太网 |
| `TRANSPORT_VPN` | 虚拟专用网络 |
| `TRANSPORT_WIFI_AWARE` | Wi-Fi Aware（NAN） |
| `TRANSPORT_LOWPAN` | 低功耗广域网（LoWPAN） |
| `TRANSPORT_TEST` | 测试网络 |
| `TRANSPORT_SATELLITE` | 卫星连接 |
| `TRANSPORT_THREAD` | Thread 网状网络 |

### 35.2.6 网络评分与选择（Network Scoring and Selection）

当多个网络都能满足一个请求时，ConnectivityService 必须选择最佳网络。网络选择算法在 Android 历史中发生了显著演变：

1. **传统评分（Legacy scoring）**（Android 12 之前）：简单的整数分数，分数高者获胜。Wi-Fi 默认值为 60，蜂窝为 50。

2. **现代评分（Modern scoring）**（Android 12 及以上）：基于策略的 `NetworkScore`，编码了多个维度：

```java
// From NetworkAgent.java
public static final int WIFI_BASE_SCORE = 60;
```

`rematchAllNetworksAndRequests()` 方法是网络选择的核心。它在每次重大网络变化时运行，遍历所有活跃请求，为每个请求找到最佳网络：

```mermaid
flowchart TD
    TRIGGER["Trigger: Network change<br/>(connect, disconnect, score change,<br/>capability change)"]
    REMATCH["rematchAllNetworksAndRequests()"]
    ITERATE["For each NetworkRequest"]
    FIND["Find best satisfying network"]
    CHECK_CAPS["Network capabilities<br/>satisfy request?"]
    CHECK_SCORE["Better score than<br/>current satisfier?"]
    ASSIGN["Assign network to request"]
    NOTIFY["Notify app callbacks"]
    LINGER["Start linger timer on<br/>previous network if unneeded"]

    TRIGGER --> REMATCH
    REMATCH --> ITERATE
    ITERATE --> FIND
    FIND --> CHECK_CAPS
    CHECK_CAPS -->|Yes| CHECK_SCORE
    CHECK_CAPS -->|No| ITERATE
    CHECK_SCORE -->|Yes| ASSIGN
    CHECK_SCORE -->|No| ITERATE
    ASSIGN --> NOTIFY
    ASSIGN --> LINGER
    LINGER --> ITERATE
```

评分考虑多种策略：

- **传输主网络（Transport primary）**：优先选择传输的主网络
- **已验证优于未验证（Validated over unvalidated）**：优先选择通过验证的网络
- **按流量计费与非按流量计费（Metered vs unmetered）**：可用时优先选择非按流量计费
- **用户偏好（User preference）**：尊重用户对网络的选择
- **VPN**：使用专门的评分规则特殊处理 VPN

### 35.2.7 链路属性（LinkProperties）

`LinkProperties` 描述网络的 IP 层配置：

- IP 地址（IPv4 和 IPv6）
- DNS 服务器
- 路由表条目
- 接口名称（例如 `wlan0`、`rmnet0`）
- MTU
- HTTP 代理设置
- NAT64 前缀（用于纯 IPv6 网络）

当 NetworkAgent 更新其 LinkProperties 时，ConnectivityService 会将相应的路由和 DNS 配置推送到 netd：

```mermaid
sequenceDiagram
    participant NA as NetworkAgent
    participant CS as ConnectivityService
    participant NETD as netd
    participant DNSR as DnsResolver
    participant KERNEL as Kernel

    NA->>CS: sendLinkProperties(lp)
    CS->>CS: Compare with previous LP
    CS->>NETD: networkAddRoute(netId, route)
    CS->>NETD: networkSetDefault(netId)
    CS->>DNSR: setResolverConfiguration(netId, servers)
    NETD->>KERNEL: RTM_NEWROUTE (Netlink)
    NETD->>KERNEL: ip rule add fwmark (routing policy)
```

### 35.2.8 网络生命周期事件与回调（Network Lifecycle Events and Callbacks）

应用通过注册的回调接收网络状态变化。ConnectivityService 支持丰富的回调事件集：

```java
// From ConnectivityService.java import block
import static android.net.ConnectivityManager.CALLBACK_AVAILABLE;
import static android.net.ConnectivityManager.CALLBACK_BLK_CHANGED;
import static android.net.ConnectivityManager.CALLBACK_CAP_CHANGED;
import static android.net.ConnectivityManager.CALLBACK_IP_CHANGED;
import static android.net.ConnectivityManager.CALLBACK_LOCAL_NETWORK_INFO_CHANGED;
import static android.net.ConnectivityManager.CALLBACK_LOSING;
import static android.net.ConnectivityManager.CALLBACK_LOST;
import static android.net.ConnectivityManager.CALLBACK_PRECHECK;
import static android.net.ConnectivityManager.CALLBACK_SUSPENDED;
import static android.net.ConnectivityManager.CALLBACK_RESUMED;
```

典型网络连接的回调生命周期：

```mermaid
sequenceDiagram
    participant App as Application
    participant CS as ConnectivityService
    participant Net as Network

    App->>CS: registerNetworkCallback(request, callback)
    Note over CS: Network connects and validates
    CS->>App: onAvailable(network)
    CS->>App: onCapabilitiesChanged(network, caps)
    CS->>App: onLinkPropertiesChanged(network, lp)
    Note over CS: Network quality degrades
    CS->>App: onCapabilitiesChanged(network, caps)
    Note over CS: Better network appears
    CS->>App: onLosing(oldNetwork, maxMs)
    CS->>App: onAvailable(newNetwork)
    Note over CS: Old network lingers, then disconnects
    CS->>App: onLost(oldNetwork)
```

### 35.2.9 基于 BPF 的流量控制（BPF-Based Traffic Control）

现代 Android 越来越多地使用 eBPF（扩展伯克利包过滤器）程序进行流量控制，替代传统的 iptables 规则。BPF 程序附加到 cgroup 钩子，以执行基于 UID 的流量策略。

```java
// Source: packages/modules/Connectivity/service/src/com/android/server/ConnectivityService.java
// BPF program attachment points
import static com.android.net.module.util.BpfUtils.BPF_CGROUP_GETSOCKOPT;
import static com.android.net.module.util.BpfUtils.BPF_CGROUP_INET4_BIND;
import static com.android.net.module.util.BpfUtils.BPF_CGROUP_INET4_CONNECT;
import static com.android.net.module.util.BpfUtils.BPF_CGROUP_INET6_BIND;
import static com.android.net.module.util.BpfUtils.BPF_CGROUP_INET6_CONNECT;
import static com.android.net.module.util.BpfUtils.BPF_CGROUP_INET_EGRESS;
import static com.android.net.module.util.BpfUtils.BPF_CGROUP_INET_INGRESS;
import static com.android.net.module.util.BpfUtils.BPF_CGROUP_INET_SOCK_CREATE;
import static com.android.net.module.util.BpfUtils.BPF_CGROUP_INET_SOCK_RELEASE;
import static com.android.net.module.util.BpfUtils.BPF_CGROUP_SETSOCKOPT;
import static com.android.net.module.util.BpfUtils.BPF_CGROUP_UDP4_RECVMSG;
import static com.android.net.module.util.BpfUtils.BPF_CGROUP_UDP4_SENDMSG;
import static com.android.net.module.util.BpfUtils.BPF_CGROUP_UDP6_RECVMSG;
import static com.android.net.module.util.BpfUtils.BPF_CGROUP_UDP6_SENDMSG;
```

这些 BPF 程序提供：

- **基于 UID 的统计（UID-based accounting）**：跟踪每个 UID 发送/接收的字节数
- **防火墙执行（Firewall enforcement）**：按照 UID 和链阻止/允许流量
- **套接字标记（Socket marking）**：在套接字创建时应用 fwmark
- **数据节省（Data saver）**：限制按流量计费网络的后台数据
- **带宽控制（Bandwidth control）**：强制实施按接口的配额

Connectivity 模块中的 `BpfNetMaps` 类管理这些映射，取代了许多传统的基于 iptables 的机制：

```java
// Source: packages/modules/Connectivity/service/src/com/android/server/BpfNetMaps.java
```

### 35.2.10 冻结应用处理（Frozen App Handling）

ConnectivityService 对冻结（缓存）的应用有精细的处理。当 ActivityManager 冻结应用时，其网络回调会被排队而非立即投递，以避免不必要的唤醒：

```java
// Source: ConnectivityService.java import block
import static com.android.server.connectivity.ConnectivityFlags.QUEUE_CALLBACKS_FOR_FROZEN_APPS;
```

当应用被解冻时，排队回调按顺序投递，确保应用拥有当前网络状态的准确视图。

---
## 35.3 Wi-Fi 框架

### 35.3.1 架构概述

AOSP 中的 Wi-Fi 框架是一个复杂的子系统，负责管理 Wi-Fi 无线电操作、网络扫描、连接管理、SoftAP（热点）、Wi-Fi Direct（P2P）和 Wi-Fi Aware（NAN）。自 Android 12 起，整个 Wi-Fi 栈作为 Mainline 模块提供。

**模块根目录：** `packages/modules/Wifi/`

```mermaid
graph TD
    subgraph "Application Layer"
        WIFIMGR["WifiManager API"]
        P2PMGR["WifiP2pManager API"]
    end

    subgraph "Wi-Fi Service (system_server)"
        WIFISVC["WifiServiceImpl"]
        AMWM["ActiveModeWarden"]
        CMM["ConcreteClientModeManager"]
        CMI["ClientModeImpl"]
        SAM["SoftApManager"]
        WFACT["WifiNetworkFactory"]
        WSEL["WifiNetworkSelector"]
        WCFG["WifiConfigManager"]
    end

    subgraph "HAL Layer"
        WNATIVE["WifiNative"]
        HALDEV["HalDeviceManager"]
        SUPPLICANT["SupplicantStaIfaceHal"]
        HOSTAPD["HostapdHal"]
        WCHIP["WifiChip (AIDL HAL)"]
    end

    subgraph "Native Layer"
        WPA["wpa_supplicant"]
        HAPD["hostapd"]
    end

    subgraph "Kernel"
        NL80211["nl80211 / cfg80211"]
        WDRIVER["Wi-Fi Driver"]
        FIRMWARE["Wi-Fi Firmware"]
    end

    WIFIMGR -->|Binder| WIFISVC
    P2PMGR -->|Binder| WIFISVC
    WIFISVC --> AMWM
    AMWM --> CMM
    AMWM --> SAM
    CMM --> CMI
    CMI --> WNATIVE
    CMI --> WFACT
    CMI --> WSEL
    CMI --> WCFG
    SAM --> WNATIVE
    WNATIVE --> HALDEV
    WNATIVE --> SUPPLICANT
    WNATIVE --> HOSTAPD
    HALDEV --> WCHIP
    SUPPLICANT --> WPA
    HOSTAPD --> HAPD
    WPA --> NL80211
    HAPD --> NL80211
    NL80211 --> WDRIVER
    WDRIVER --> FIRMWARE
```

### 35.3.2 WifiServiceImpl

`WifiServiceImpl` 是面向 Binder 的服务，实现了 `IWifiManager`。它处理来自应用程序的所有公共 API 调用，并将工作委托给内部组件。

**源文件：**
`packages/modules/Wifi/service/java/com/android/server/wifi/WifiServiceImpl.java`

```java
// Source: packages/modules/Wifi/service/java/com/android/server/wifi/WifiServiceImpl.java
// WifiServiceImpl handles dozens of Wi-Fi manager APIs including:
// - Scan management (IScanResultsCallback)
// - Network suggestions (ISuggestionConnectionStatusListener)
// - SoftAP control (ISoftApCallback)
// - P2P operations
// - Traffic state monitoring (ITrafficStateCallback)
// - Verbose logging control
// - DPP (Device Provisioning Protocol)
// - TWT (Target Wake Time)
```

主要职责包括：

- 权限强制执行（位置信息、Wi-Fi 状态变更等）
- API 参数验证
- 将模式变更委托给 `ActiveModeWarden`
- 广播 Wi-Fi 状态变更
- 管理仅限本地的热点请求

### 35.3.3 ClientModeImpl：Wi-Fi 状态机

`ClientModeImpl` 是 Wi-Fi 连接的核心工作组件。它扩展了 `StateMachine`，并管理 Wi-Fi 连接的完整生命周期：从扫描、身份验证到 DHCP 和完全连接。

**源文件：**
`packages/modules/Wifi/service/java/com/android/server/wifi/ClientModeImpl.java`

```java
// Source: packages/modules/Wifi/service/java/com/android/server/wifi/ClientModeImpl.java
public class ClientModeImpl extends StateMachine implements ClientMode {
    // Roles for this client mode interface
    // ROLE_CLIENT_PRIMARY - the main STA interface
    // ROLE_CLIENT_LOCAL_ONLY - local-only connection
    // ROLE_CLIENT_SECONDARY_LONG_LIVED - persistent secondary
    // ROLE_CLIENT_SECONDARY_TRANSIENT - temporary secondary (MBB)
    // ROLE_CLIENT_SCAN_ONLY - scan-only mode
    // ...
}
```

该状态机包含以下关键状态：

```mermaid
stateDiagram-v2
    [*] --> DefaultState
    DefaultState --> ConnectableState: Wi-Fi enabled

    state ConnectableState {
        [*] --> DisconnectedState
        DisconnectedState --> L2ConnectingState: Connect command
        L2ConnectingState --> L2ConnectedState: Association success
        L2ConnectingState --> DisconnectedState: Association failure

        state L2ConnectedState {
            [*] --> WaitBeforeL3ProvisioningState
            WaitBeforeL3ProvisioningState --> L3ProvisioningState: Ready
            L3ProvisioningState --> L3ConnectedState: DHCP success
            L3ProvisioningState --> DisconnectedState: DHCP failure

            state L3ConnectedState {
                [*] --> ConnectedState
                ConnectedState --> RoamingState: Roaming
                RoamingState --> ConnectedState: Roam complete
            }
        }
        L2ConnectedState --> DisconnectedState: Disconnect
    }
```

**状态描述：**

| 状态 | 描述 |
|-------|-------------|
| `DefaultState` | Wi-Fi 关闭或正在初始化 |
| `ConnectableState` | Wi-Fi 已开启并准备连接 |
| `DisconnectedState` | 未关联任何接入点（AP） |
| `L2ConnectingState` | 正在尝试 802.11 关联 |
| `L2ConnectedState` | 已在 L2 层关联，等待 L3 层 |
| `WaitBeforeL3ProvisioningState` | IP 配置前的短暂暂停 |
| `L3ProvisioningState` | 运行 DHCP 或静态 IP 配置 |
| `L3ConnectedState` | 建立完整的 IP 连接 |
| `ConnectedState` | 稳定的已连接状态 |
| `RoamingState` | 在 AP 之间切换 |

### 35.3.4 WifiNative：HAL 桥接器

`WifiNative` 充当 Java Wi-Fi 框架与原生 Wi-Fi HAL（硬件抽象层）之间的接口。它管理硬件接口、委托 supplicant 操作，并处理扫描结果。

**源文件：**
`packages/modules/Wifi/service/java/com/android/server/wifi/WifiNative.java`

```java
// Source: packages/modules/Wifi/service/java/com/android/server/wifi/WifiNative.java
// WifiNative creates and manages different interface types:
// HDM_CREATE_IFACE_STA - Station (client) interface
// HDM_CREATE_IFACE_AP - Access Point interface
// HDM_CREATE_IFACE_AP_BRIDGE - Bridged AP (dual-band)
// HDM_CREATE_IFACE_P2P - Wi-Fi Direct interface
// HDM_CREATE_IFACE_NAN - Wi-Fi Aware interface
```

HAL 通信路径：

```mermaid
graph LR
    WN["WifiNative"]
    HDM["HalDeviceManager"]
    CHIP["WifiChip<br/>(AIDL HAL)"]
    SIFACE["SupplicantStaIfaceHal"]
    WPA["wpa_supplicant"]

    WN --> HDM
    WN --> SIFACE
    HDM --> CHIP
    SIFACE --> WPA
```

### 35.3.5 wpa_supplicant 集成

Android 使用行业标准的 `wpa_supplicant` 进行 802.11 身份验证。`SupplicantStaIfaceHal` 类通过 AIDL 接口与 wpa_supplicant 通信，处理：

- WPA/WPA2/WPA3 身份验证
- 802.1X 企业级身份验证（EAP-TLS、EAP-TTLS、EAP-PEAP、EAP-SIM 等）
- FILS（快速初始链路设置）以减少连接时间
- OWE（机会性无线加密）用于开放网络
- SAE（对等同时验证）用于 WPA3
- DPP（设备配置协议）便于轻松入网

`SupplicantStaIfaceHal` 不绑定单一传输方式。其工厂方法 `createStaIfaceHalMockable()`（位于 `packages/modules/Wifi/service/java/com/android/server/wifi/SupplicantStaIfaceHal.java`）会按照严格的优先级顺序选择第一个可用的后端：首先是 AIDL *主线*实现（即 Wi-Fi APEX 中包含的 supplicant 二进制文件，详见第 35.27 节），然后是 AIDL *供应商*实现（位于供应商分区的 supplicant），最后是传统的 HIDL 实现。每个候选都暴露 `isServiceAvailable()` / `serviceDeclared()` 探针；第一个返回“是”的胜出。在 `SupplicantP2pIfaceHal` 中，Wi-Fi Direct 也存在相同的三层选择机制。

### 35.3.6 网络选择

`WifiNetworkSelector` 评估可用的扫描结果，并选择最佳网络进行连接。它考虑以下因素：

1. **已保存网络的优先级**：用户配置的偏好
2. **信号强度（RSSI）**：按频段加权（2.4 GHz、5 GHz、6 GHz）
3. **安全类型**：优先选择更强的安全性
4. **历史性能**：历史连接质量指标
5. **网络建议**：应用建议的网络
6. **企业策略**：设备管理员限制
7. **被屏蔽的网络**：因失败而暂时禁用

### 35.3.7 SoftAP（移动热点）

`SoftApManager` 处理移动热点功能，通过自身的状态机管理 AP 接口的生命周期。

**源文件：**
`packages/modules/Wifi/service/java/com/android/server/wifi/SoftApManager.java`

```java
// Source: packages/modules/Wifi/service/java/com/android/server/wifi/SoftApManager.java
public class SoftApManager implements ActiveModeManager {
    private static final String TAG = "SoftApManager";
    // SoftAP manages the AP mode lifecycle:
    // - Interface creation (via WifiNative/HalDeviceManager)
    // - Channel selection (considering coexistence)
    // - Client connection/disconnection tracking
    // - Bridged AP mode (dual-band simultaneous)
    // - Idle timeout management
    // ...
}
```

SoftAP 特性包括：

- **双频支持**：桥接 AP 模式可同时提供 2.4 GHz 和 5 GHz
- **客户端管理**：跟踪已连接的客户端，强制执行最大客户端限制
- **共存**：`CoexManager` 处理与蜂窝频段的干扰
- **自动关闭**：无客户端连接时可配置的空闲超时
- **WPA3-SAE**：热点模式下支持 WPA3 安全性
- **MAC 随机化**：对 AP BSSID 采用隐私保护的 MAC

### 35.3.8 Wi-Fi Direct（P2P）

Wi-Fi Direct 允许设备无需接入点直接连接。该实现位于 `packages/modules/Wifi/service/java/com/android/server/wifi/p2p/`，并由 `WifiP2pServiceImpl` 管理。

P2P 连接流程：

```mermaid
sequenceDiagram
    participant DevA as Device A
    participant P2PA as P2P Service A
    participant P2PB as P2P Service B
    participant DevB as Device B

    DevA->>P2PA: discoverPeers()
    P2PA->>P2PB: Probe Request/Response
    P2PA->>DevA: onPeersAvailable(peers)
    DevA->>P2PA: connect(peer)
    P2PA->>P2PB: GO Negotiation Request
    P2PB->>P2PA: GO Negotiation Response
    P2PA->>P2PB: GO Negotiation Confirm
    Note over P2PA,P2PB: Group Owner elected
    P2PA->>P2PB: Provision Discovery
    P2PB->>P2PA: WPS Exchange
    Note over P2PA,P2PB: Group formed
    P2PA->>DevA: onConnectionInfoAvailable()
    P2PB->>DevB: onConnectionInfoAvailable()
```

### 35.3.9 多链路操作（MLO）与 Wi-Fi 7

现代 AOSP 包含对 Wi-Fi 7（802.11be）特性的支持，包括多链路操作。Wi-Fi 框架中的 `MloLink` 类表示 MLO 连接中的单个链路：

```java
// From ClientModeImpl.java imports
import android.net.wifi.MloLink;
```

MLO 支持跨多个信道和频段同时传输，显著提高了吞吐量和延迟表现。

---
## 35.4 netd（Network Daemon，网络守护进程）

### 35.4.1 概述

`netd` 是一个原生守护进程，负责代表 Android 框架配置 Linux 内核的网络子系统。它以特权进程运行，是路由表操作、防火墙规则管理、带宽控制和接口配置的主要通路。

**源代码目录：** `system/netd/`

```mermaid
graph TD
    subgraph "Framework (Java)"
        CS["ConnectivityService"]
        TS["TetheringService"]
        NMS["NetworkManagementService"]
    end

    subgraph "netd (C++)"
        NNS["NetdNativeService<br/>(AIDL Binder)"]
        NC["NetworkController"]
        BC["BandwidthController"]
        FC["FirewallController"]
        RC["RouteController"]
        TC_CTRL["TetherController"]
        IC["InterfaceController"]
        XC["XfrmController"]
        IT["IdletimerController"]
        WC["WakeupController"]
        SC["StrictController"]
    end

    subgraph "Kernel"
        IPTABLES["iptables / ip6tables"]
        NFTABLES["nftables"]
        NETLINK_K["Netlink Socket"]
        XFRM["IPsec / XFRM"]
        ROUTING["Routing Tables"]
    end

    CS -->|Binder IPC| NNS
    TS -->|Binder IPC| NNS
    NMS -->|Binder IPC| NNS
    NNS --> NC
    NNS --> BC
    NNS --> FC
    NNS --> RC
    NNS --> TC_CTRL
    NNS --> IC
    NNS --> XC
    NNS --> IT
    NNS --> WC
    NNS --> SC
    NC --> ROUTING
    BC --> IPTABLES
    FC --> IPTABLES
    RC --> NETLINK_K
    TC_CTRL --> IPTABLES
    TC_CTRL --> NFTABLES
    IC --> NETLINK_K
    XC --> XFRM
```

### 35.4.2 NetdNativeService：Binder 接口

`NetdNativeService` 通过 AIDL Binder 暴露 netd 的功能。它是框架调用者的唯一入口点。

**源文件：** `system/netd/server/NetdNativeService.h`

```cpp
// Source: system/netd/server/NetdNativeService.h
class NetdNativeService : public BinderService<NetdNativeService>, public BnNetd {
  public:
    NetdNativeService();
    static status_t start();
    static char const* getServiceName() { return "netd"; }

    // Firewall commands
    binder::Status firewallReplaceUidChain(const std::string& chainName,
                                           bool isAllowlist,
                                           const std::vector<int32_t>& uids,
                                           bool* ret) override;
    binder::Status firewallSetFirewallType(int32_t firewallType) override;
    binder::Status firewallSetInterfaceRule(const std::string& ifName,
                                            int32_t firewallRule) override;
    binder::Status firewallSetUidRule(int32_t childChain, int32_t uid,
                                      int32_t firewallRule) override;

    // Bandwidth control commands
    binder::Status bandwidthEnableDataSaver(bool enable, bool *ret) override;
    binder::Status bandwidthSetInterfaceQuota(const std::string& ifName,
                                              int64_t bytes) override;
    binder::Status bandwidthSetGlobalAlert(int64_t bytes) override;
    binder::Status bandwidthAddNaughtyApp(int32_t uid) override;
    binder::Status bandwidthAddNiceApp(int32_t uid) override;

    // Network and routing commands
    binder::Status networkCreate(const NativeNetworkConfig& config) override;
    binder::Status networkDestroy(int32_t netId) override;
    binder::Status networkAddInterface(int32_t netId,
                                       const std::string& iface) override;
    binder::Status networkAddRoute(int32_t netId, const std::string& ifName,
                                   const std::string& destination,
                                   const std::string& nextHop) override;
    binder::Status networkSetDefault(int32_t netId) override;

    // Socket operations
    binder::Status socketDestroy(const std::vector<UidRangeParcel>& uids,
                                 const std::vector<int32_t>& skipUids) override;
    // ...
};
```

### 35.4.3 NetworkController：路由与网络

`NetworkController` 负责管理 netd 内部网络抽象层的创建与配置。每个网络（物理、虚拟、本地或不可达网络）都有自己的路由表与策略规则。

**源文件：** `system/netd/server/NetworkController.cpp`

```cpp
// Source: system/netd/server/NetworkController.cpp
// THREAD-SAFETY
// The methods in this file are called from multiple threads (from
// CommandListener, FwmarkServer and DnsProxyListener). So, all accesses
// to shared state are guarded by a lock.

class NetworkController::DelegateImpl : public PhysicalNetwork::Delegate {
  public:
    explicit DelegateImpl(NetworkController* networkController);

    [[nodiscard]] int modifyFallthrough(unsigned vpnNetId,
                                        const std::string& physicalInterface,
                                        Permission permission, bool add);
  // ...
};
```

netd 中的网络类型：

| 类型 | 类 | 用途 |
|------|-------|---------|
| Physical（物理） | `PhysicalNetwork` | Wi-Fi、蜂窝网络、以太网 |
| Virtual（虚拟） | `VirtualNetwork` | VPN 网络 |
| Local（本地） | `LocalNetwork` | localhost 与本地接口 |
| Unreachable（不可达） | `UnreachableNetwork` | 阻止流量（拒绝路由） |
| Dummy（虚拟） | `DummyNetwork` | 测试/占位网络 |

### 35.4.4 iptables 链架构

netd 将 iptables 规则组织成精心排序的链。排序对于正确运行至关重要，并已在源代码中明确记录。

**源文件：** `system/netd/server/Controllers.cpp`

```cpp
// Source: system/netd/server/Controllers.cpp
// ORDERING IS CRITICAL, AND SHOULD BE TRIPLE-CHECKED WITH EACH CHANGE.

static const std::vector<const char*> FILTER_INPUT = {
    OEM_IPTABLES_FILTER_INPUT,
    BandwidthController::LOCAL_INPUT,     // "bw_INPUT"
    FirewallController::LOCAL_INPUT,      // "fw_INPUT"
};

static const std::vector<const char*> FILTER_FORWARD = {
    OEM_IPTABLES_FILTER_FORWARD,
    FirewallController::LOCAL_FORWARD,    // "fw_FORWARD"
    BandwidthController::LOCAL_FORWARD,   // "bw_FORWARD"
    TetherController::LOCAL_FORWARD,      // tethering forwarding
};

static const std::vector<const char*> FILTER_OUTPUT = {
    OEM_IPTABLES_FILTER_OUTPUT,
    FirewallController::LOCAL_OUTPUT,     // "fw_OUTPUT"
    StrictController::LOCAL_OUTPUT,       // cleartext enforcement
    BandwidthController::LOCAL_OUTPUT,    // "bw_OUTPUT"
};

static const std::vector<const char*> RAW_PREROUTING = {
    IdletimerController::LOCAL_RAW_PREROUTING,
    BandwidthController::LOCAL_RAW_PREROUTING,
    TetherController::LOCAL_RAW_PREROUTING,
};

static const std::vector<const char*> MANGLE_POSTROUTING = {
    OEM_IPTABLES_MANGLE_POSTROUTING,
    BandwidthController::LOCAL_MANGLE_POSTROUTING,
    IdletimerController::LOCAL_MANGLE_POSTROUTING,
};

static const std::vector<const char*> MANGLE_INPUT = {
    CONNMARK_MANGLE_INPUT,
    WakeupController::LOCAL_MANGLE_INPUT,
    RouteController::LOCAL_MANGLE_INPUT,
};
```

入站数据包的链执行顺序：

```mermaid
graph TD
    PKT["Incoming Packet"] --> RAW["raw/PREROUTING"]
    RAW --> |"idletimer<br/>bw_raw_PREROUTING<br/>tether_raw_PREROUTING"| MANGLE_PRE["mangle/PREROUTING"]
    MANGLE_PRE --> NAT_PRE["nat/PREROUTING"]
    NAT_PRE --> ROUTE["Routing Decision"]
    ROUTE -->|"Local"| MANGLE_IN["mangle/INPUT"]
    ROUTE -->|"Forward"| MANGLE_FWD["mangle/FORWARD"]

    MANGLE_IN -->|"connmark<br/>wakeup<br/>route"| FILTER_IN["filter/INPUT"]
    FILTER_IN -->|"OEM<br/>bw_INPUT<br/>fw_INPUT"| LOCAL["Local Process"]

    MANGLE_FWD --> FILTER_FWD["filter/FORWARD"]
    FILTER_FWD -->|"OEM<br/>fw_FORWARD<br/>bw_FORWARD<br/>tether"| MANGLE_POST["mangle/POSTROUTING"]
    MANGLE_POST -->|"OEM<br/>bw_mangle_POST<br/>idletimer"| NAT_POST["nat/POSTROUTING"]
    NAT_POST --> OUT["Network Interface"]
```

### 35.4.5 BandwidthController（带宽控制器）

`BandwidthController` 使用 iptables 配额规则和 BPF 程序来实现数据使用跟踪与强制执行。

**源文件：** `system/netd/server/BandwidthController.cpp`

```cpp
// Source: system/netd/server/BandwidthController.cpp
const char BandwidthController::LOCAL_INPUT[] = "bw_INPUT";
const char BandwidthController::LOCAL_FORWARD[] = "bw_FORWARD";
const char BandwidthController::LOCAL_OUTPUT[] = "bw_OUTPUT";
const char BandwidthController::LOCAL_RAW_PREROUTING[] = "bw_raw_PREROUTING";
const char BandwidthController::LOCAL_MANGLE_POSTROUTING[] = "bw_mangle_POSTROUTING";
const char BandwidthController::LOCAL_GLOBAL_ALERT[] = "bw_global_alert";
```

带宽控制特性：

- **按接口限额**：限制特定接口上的数据使用量
- **全局告警**：当总使用量超过阈值时发出通知
- **违规应用**：被阻止使用按流量计费网络的 UID（数据节省器）
- **豁免应用**：不受数据节省器限制的 UID
- **共享高成本链**：所有按流量计费接口的全局配额

```cpp
// Source: system/netd/server/BandwidthController.cpp
// Comments explaining the rule structure:
//  * global quota for all costly interfaces uses a single costly chain:
//   . initial rules
//     iptables -N bw_costly_shared
//     iptables -I bw_INPUT -i iface0 -j bw_costly_shared
//     iptables -I bw_OUTPUT -o iface0 -j bw_costly_shared
//     iptables -I bw_costly_shared -m quota \! --quota 500000 \
//         -j REJECT --reject-with icmp-net-prohibited
//     iptables -A bw_costly_shared -j bw_penalty_box
//     iptables -A bw_penalty_box -j bw_happy_box
```

### 35.4.6 FirewallController（防火墙控制器）

`FirewallController` 管理基于 UID 的网络访问规则，实现了用于休眠模式、电池节省器和应用待命状态的 Android 防火墙链。

**源文件：** `system/netd/server/FirewallController.cpp`

```cpp
// Source: system/netd/server/FirewallController.cpp
const char FirewallController::TABLE[] = "filter";
const char FirewallController::LOCAL_INPUT[] = "fw_INPUT";
const char FirewallController::LOCAL_OUTPUT[] = "fw_OUTPUT";
const char FirewallController::LOCAL_FORWARD[] = "fw_FORWARD";

// ICMPv6 types that are required for any form of IPv6 connectivity to work.
const char* const FirewallController::ICMPV6_TYPES[] = {
    "packet-too-big",
    "router-solicitation",
    "router-advertisement",
    "neighbour-solicitation",
    "neighbour-advertisement",
    "redirect",
};
```

防火墙支持两种模式：

- **黑名单模式（Denylist）**（默认）：除非显式拒绝，否则允许所有流量
- **白名单模式（Allowlist）**：除非显式允许，否则阻止所有流量

上述以接口为作用域的 `fw_INPUT`/`fw_OUTPUT`/`fw_FORWARD` 链仍然是 `FirewallController` 拥有的 iptables 链。然而，基于策略的省电链不再是 iptables 的子链：如 §35.2.9 所述，它们已被移入 BPF 并由 Connectivity 模块中的 `BpfNetMaps` 执行。它们不再通过 `FirewallController` 的链名标识，而是通过 `FIREWALL_CHAIN_*` 常量（位于 `ConnectivityManager` / `packages/modules/Connectivity/.../BpfNetMapsConstants.java`）标识，但名称和语义一一对应：

| BPF 防火墙链 | 用途 | 模式 |
|-------|---------|------|
| `FIREWALL_CHAIN_DOZABLE` | 休眠模式白名单 | 白名单 |
| `FIREWALL_CHAIN_STANDBY` | 应用待命黑名单 | 黑名单 |
| `FIREWALL_CHAIN_POWERSAVE` | 电池节省器白名单 | 白名单 |
| `FIREWALL_CHAIN_RESTRICTED` | 后台限制白名单 | 白名单 |
| `FIREWALL_CHAIN_LOW_POWER_STANDBY` | 低功耗待命白名单 | 白名单 |
| `FIREWALL_CHAIN_BACKGROUND` | 后台网络访问白名单 | 白名单 |

### 35.4.7 RouteController（路由控制器）

`RouteController` 管理 Linux 路由表与策略规则。每个网络都有自己的路由表，由 netId 标识。策略路由规则使用 fwmark（防火墙标记）将数据包引导到正确的路由表。

路由架构：

```mermaid
graph TD
    SOCKET["Socket with fwmark"] --> PR["Policy Routing Rules"]
    PR --> |"fwmark = netId 100"| RT100["Table 100<br/>(Wi-Fi routes)"]
    PR --> |"fwmark = netId 101"| RT101["Table 101<br/>(Cellular routes)"]
    PR --> |"fwmark = netId 102"| RT102["Table 102<br/>(VPN routes)"]
    PR --> |"no mark / default"| RTMAIN["Main Table<br/>(default network)"]

    RT100 --> IF_WLAN["wlan0"]
    RT101 --> IF_RMNET["rmnet0"]
    RT102 --> IF_TUN["tun0"]
    RTMAIN --> IF_DEFAULT["Default Interface"]
```

### 35.4.8 XfrmController：IPsec

`XfrmController` 管理 Linux XFRM（IPsec 变换）操作，用于 VPN 和其他加密隧道需求：

**源文件：** `system/netd/server/XfrmController.cpp`

它处理：

- 安全关联（Security Association, SA）的创建与删除
- 安全策略（Security Policy, SP）的配置
- 隧道接口管理
- ESP（封装安全载荷，Encapsulating Security Payload）配置
- SPI（安全参数索引，Security Parameter Index）分配

### 35.4.9 FwmarkServer

`FwmarkServer` 是 netd 内部的 UNIX 域套接字服务器，负责处理套接字标记。当创建套接字时，C 库（`bionic`）会连接到 FwmarkServer，该服务器会根据进程的 UID、默认网络以及任何显式网络绑定来应用适当的 fwmark（防火墙标记）。

**源文件：** `system/netd/server/FwmarkServer.cpp`

这一机制确保每个套接字都能自动通过正确的网络进行路由，无需应用程序干预。

---
## 35.5 DNS 解析器（DNS Resolver）

### 35.5.1 架构（Architecture）

DNS 解析器（DNS resolver）作为 netd 进程中的一个模块运行（作为共享库链接），但作为独立的 Mainline 模块维护，以实现独立更新。

**模块根目录：** `packages/modules/DnsResolver/`

```mermaid
graph TD
    subgraph "Application"
        APP["App calls getaddrinfo()"]
    end

    subgraph "Bionic"
        BIONIC["DNS client in libc"]
    end

    subgraph "DnsResolver Module"
        DPL["DnsProxyListener<br/>(UNIX socket)"]
        RESOLV["Resolver Core"]
        CACHE["DNS Cache<br/>(per-network)"]
        DOT["DnsTlsTransport<br/>(DNS-over-TLS)"]
        DOH["DoH Engine<br/>(DNS-over-HTTPS)"]
        PDNS["PrivateDnsConfiguration"]
    end

    subgraph "External"
        DNS53["DNS Server<br/>(port 53)"]
        DNS853["DoT Server<br/>(port 853)"]
        DNS443["DoH Server<br/>(port 443)"]
    end

    APP --> BIONIC
    BIONIC -->|"UNIX socket"| DPL
    DPL --> RESOLV
    RESOLV --> CACHE
    RESOLV -->|"Plaintext"| DNS53
    RESOLV -->|"TLS"| DOT
    RESOLV -->|"HTTPS"| DOH
    DOT --> DNS853
    DOH --> DNS443
    PDNS --> DOT
    PDNS --> DOH
```

### 35.5.2 初始化（Initialization）

当 netd 启动时，通过 `resolv_init()` 函数初始化解析器：

**源文件：** `packages/modules/DnsResolver/DnsResolver.cpp`

```cpp
// Source: packages/modules/DnsResolver/DnsResolver.cpp
bool resolv_init(const ResolverNetdCallbacks* callbacks) {
    android::base::InitLogging(/*argv=*/nullptr);
    LOG(INFO) << __func__ << ": Initializing resolver";
    const bool isDebug = isDebuggable();
    resolv_set_log_severity(isDebug
        ? android::base::INFO
        : android::base::WARNING);
    doh_init_logger(isDebug
        ? DOH_LOG_LEVEL_INFO
        : DOH_LOG_LEVEL_WARN);

    using android::net::gApiLevel;
    gApiLevel = getApiLevel();
    using android::net::gResNetdCallbacks;
    gResNetdCallbacks.check_calling_permission =
        callbacks->check_calling_permission;
    gResNetdCallbacks.get_network_context =
        callbacks->get_network_context;
    gResNetdCallbacks.log = callbacks->log;
    if (gApiLevel >= 30) {
        gResNetdCallbacks.tagSocket = callbacks->tagSocket;
        gResNetdCallbacks.evaluate_domain_name =
            callbacks->evaluate_domain_name;
    }
    android::net::gDnsResolv = android::net::DnsResolver::getInstance();
    return android::net::gDnsResolv->start();
}
```

`DnsResolver::start()` 方法启动两个关键组件：

1. `DnsProxyListener`：在 UNIX 域套接字（UNIX domain socket）上监听 DNS 查询
2. `DnsResolverService`：用于配置的 AIDL Binder 接口（AIDL Binder interface）

```cpp
// Source: packages/modules/DnsResolver/DnsResolver.cpp
bool DnsResolver::start() {
    if (!verifyCallbacks()) {
        LOG(ERROR) << __func__ << ": Callback verification failed";
        return false;
    }
    if (mDnsProxyListener.startListener()) {
        PLOG(ERROR) << __func__ << ": Unable to start DnsProxyListener";
        return false;
    }
    binder_status_t ret;
    if ((ret = DnsResolverService::start()) != STATUS_OK) {
        LOG(ERROR) << __func__
                   << ": Unable to start DnsResolverService: " << ret;
        return false;
    }
    return true;
}
```

### 35.5.3 DNS 查询流程（DNS Query Flow）

当应用调用 `InetAddress.getByName()` 或 `getaddrinfo()` 时，查询遵循以下路径：

```mermaid
sequenceDiagram
    participant App as Application
    participant Bionic as Bionic libc
    participant DPL as DnsProxyListener
    participant Cache as DNS Cache
    participant Private as PrivateDnsConfig
    participant DoT as DnsTlsTransport
    participant DoH as DoH Engine
    participant Server as DNS Server

    App->>Bionic: getaddrinfo("example.com")
    Bionic->>DPL: Send query via UNIX socket
    DPL->>Cache: Check cache (per-network)
    alt Cache hit
        Cache-->>DPL: Return cached result
    else Cache miss
        DPL->>Private: Check private DNS mode
        alt Private DNS enabled (DoT)
            Private->>DoT: Forward query
            DoT->>Server: TLS-encrypted query (port 853)
            Server-->>DoT: Response
            DoT-->>Private: Decrypted response
        else Private DNS enabled (DoH)
            Private->>DoH: Forward query
            DoH->>Server: HTTPS query (port 443)
            Server-->>DoH: Response
            DoH-->>Private: Decrypted response
        else Plaintext DNS
            DPL->>Server: UDP query (port 53)
            Server-->>DPL: Response
        end
        DPL->>Cache: Store result
    end
    DPL-->>Bionic: Return addresses
    Bionic-->>App: InetAddress[]
```

### 35.5.4 DNS over TLS (DoT)

`DnsTlsTransport` 类实现了 DNS-over-TLS（RFC 7858），用于在端口 853 上加密 DNS 查询。

**源文件：** `packages/modules/DnsResolver/DnsTlsTransport.cpp`

```cpp
// Source: packages/modules/DnsResolver/DnsTlsTransport.cpp
namespace {
// Make a DNS query for the hostname
// "<random>-dnsotls-ds.metric.gstatic.com".
// This is used for DoT validation probing.
std::vector<uint8_t> makeDnsQuery() {
    static const char kDnsSafeChars[] =
            "abcdefhijklmnopqrstuvwxyz"
            "ABCDEFHIJKLMNOPQRSTUVWXYZ"
            "0123456789";
    // ... builds a DNS query with random prefix for validation
}
}  // namespace
```

DoT 实现具有以下特性：

- **会话缓存（Session caching）**：重用 TLS 会话以减少握手开销
- **连接复用（Connection reuse）**：在持久连接上多路复用查询
- **验证（Validation）**：在激活 DoT 服务器之前对其进行探测
- **故障切换（Failover）**：如果 DoT 失败，回退到明文 DNS

DoT 栈中的关键类：

| 类（Class） | 文件（File） | 角色（Role） |
|-------|------|------|
| `DnsTlsTransport` | `DnsTlsTransport.cpp` | 连接管理 |
| `DnsTlsSocket` | `DnsTlsSocket.cpp` | TLS 套接字封装 |
| `DnsTlsDispatcher` | `DnsTlsDispatcher.cpp` | 查询路由 |
| `DnsTlsQueryMap` | `DnsTlsQueryMap.cpp` | 查询/响应匹配 |
| `DnsTlsSessionCache` | `DnsTlsSessionCache.cpp` | TLS 会话重用 |
| `DnsTlsServer` | `DnsTlsServer.cpp` | 服务器表示 |

### 35.5.5 DNS over HTTPS (DoH)

DoH 支持在 Android 13 中添加，通过 HTTPS（RFC 8484）提供 DNS 加密。DoH 引擎使用 Rust 实现，以提高内存安全性和性能。

**源文件：** `packages/modules/DnsResolver/PrivateDnsConfiguration.cpp`

```cpp
// Source: packages/modules/DnsResolver/PrivateDnsConfiguration.cpp
FeatureFlags makeDohFeatureFlags() {
    const Experiments* const instance = Experiments::getInstance();
    const auto getTimeout = [&](const std::string_view key,
                                 int defaultValue) -> uint64_t {
        static constexpr int kMinTimeoutMs = 1000;
        uint64_t timeout = instance->getFlag(key, defaultValue);
        if (timeout < kMinTimeoutMs) {
            timeout = kMinTimeoutMs;
        }
        return timeout;
    };

    return FeatureFlags{
        .probe_timeout_ms = getTimeout("doh_probe_timeout_ms",
            PrivateDnsConfiguration::kDohProbeDefaultTimeoutMs),
        .idle_timeout_ms = getTimeout("doh_idle_timeout_ms",
            PrivateDnsConfiguration::kDohIdleDefaultTimeoutMs),
        .use_session_resumption =
            instance->getFlag("doh_session_resumption", 0) == 1,
        .enable_early_data =
            instance->getFlag("doh_early_data", 0) == 1,
    };
}
```

DoH 特性标志允许服务器端控制以下内容：

- **探测超时（Probe timeout）**：等待 DoH 验证的时间
- **空闲超时（Idle timeout）**：保持空闲连接打开的时间
- **会话恢复（Session resumption）**：TLS 1.3 会话恢复（0-RTT）
- **早期数据（Early data）**：TLS 1.3 早期数据，用于减少延迟

### 35.5.6 私有 DNS 配置（Private DNS Configuration）

`PrivateDnsConfiguration` 类管理私有 DNS（DoT/DoH）服务器的生命周期，包括验证和故障切换。

**源文件：** `packages/modules/DnsResolver/PrivateDnsConfiguration.cpp`

```cpp
// Source: packages/modules/DnsResolver/PrivateDnsConfiguration.cpp
// Returns the sorted (sort IPv6 before IPv4) servers.
std::vector<std::string> sortServers(
        const std::vector<std::string>& servers) {
    std::vector<std::string> out = servers;
    std::sort(out.begin(), out.end(),
        [](std::string a, std::string b) {
            return IPAddress::forString(a) > IPAddress::forString(b);
        });
    return out;
}
```

私有 DNS 模式：

1. **关闭（Off）**：所有 DNS 查询均为明文
2. **机会主义（Opportunistic）**（默认）：尝试 DoT/DoH，回退到明文
3. **严格（Strict）**：强制使用 DoT/DoH；如果不可用则失败

验证状态机：

```mermaid
stateDiagram-v2
    [*] --> Unknown: Server configured
    Unknown --> InProgress: Start validation
    InProgress --> Success: Probe successful
    InProgress --> Fail: Probe failed
    Success --> InProgress: Re-validation needed
    Fail --> InProgress: Retry with backoff
    Success --> [*]: Server removed
    Fail --> [*]: Server removed
```

### 35.5.7 Dns64 和 NAT64

`Dns64Configuration` 类处理仅 IPv6 网络上的 DNS64 前缀发现。当网络没有 IPv4 连接时，DNS64 从 A 记录合成 AAAA 记录，而 NAT64（由连接模块中的 clatd 处理）转换数据包。

**源文件：** `packages/modules/DnsResolver/Dns64Configuration.cpp`

### 35.5.8 每网络 DNS 缓存（Per-Network DNS Cache）

解析器为每个网络 ID 维护独立的 DNS 缓存。这可以防止跨网络的 DNS 缓存投毒（DNS cache poisoning），并确保响应适合网络上下文（例如，门户验证响应不会被缓存到全局 DNS 中）。

关键缓存行为：

- **基于 TTL 的过期（TTL-based expiry）**：遵守 DNS 记录 TTL 值
- **网络隔离（Network isolation）**：每个 netId 有独立的缓存
- **否定缓存（Negative caching）**：缓存 NXDOMAIN 响应
- **缓存刷新（Cache flushing）**：在网络变化时触发

### 35.5.9 DNS 查询日志（DNS Query Logging）

`DnsQueryLog` 类提供 DNS 查询的诊断日志记录：

**源文件：** `packages/modules/DnsResolver/DnsQueryLog.cpp`

这允许通过 `dumpsys dnsresolver` 进行调试，并为 DNS 性能监控收集指标。

---
## 35.6 VPN 框架（VPN Framework）

### 35.6.1 架构概述（Architecture Overview）

Android 的 VPN 框架支持多种 VPN 类型：第三方 VPN 应用（VpnService API）、平台管理的 IKEv2 VPN，以及传统的 PPTP/L2TP VPN。核心实现位于 `Vpn` 类中。

**源文件：**
`frameworks/base/services/core/java/com/android/server/connectivity/Vpn.java`

```mermaid
graph TD
    subgraph "Application"
        VPNAPP["VPN App<br/>(extends VpnService)"]
        IKEV2["Platform VPN<br/>(IKEv2 profile)"]
    end

    subgraph "Framework"
        VPN["Vpn.java"]
        VPNSVC["VpnService API"]
        IKESESS["IkeSession"]
        NA_VPN["VPN NetworkAgent"]
        CS["ConnectivityService"]
    end

    subgraph "Kernel"
        TUN["TUN/TAP Interface"]
        IPSEC["IPsec (XFRM)"]
        ROUTING_VPN["VPN Routing Table"]
    end

    VPNAPP -->|"Bind"| VPNSVC
    VPNSVC --> VPN
    IKEV2 --> IKESESS
    IKESESS --> VPN
    VPN --> NA_VPN
    NA_VPN --> CS
    VPN -->|"Configure"| TUN
    VPN -->|"Configure"| IPSEC
    VPN -->|"Configure"| ROUTING_VPN
```

### 35.6.2 Vpn 类（The Vpn Class）

`Vpn` 类是连接栈（connectivity stack）中最复杂的类之一，同时处理第三方 VPN 应用和平台管理的 VPN。

```java
// Source: frameworks/base/services/core/java/com/android/server/connectivity/Vpn.java
public class Vpn {
    private static final String NETWORKTYPE = "VPN";
    private static final String TAG = "Vpn";

    // VPN launch idle allowlist duration
    private static final long VPN_LAUNCH_IDLE_ALLOWLIST_DURATION_MS = 60 * 1000;

    // IKEv2 retry delays with exponential backoff
    private static final long[] IKEV2_VPN_RETRY_DELAYS_MS =
            {1_000L, 2_000L, 5_000L, 30_000L, 60_000L, 300_000L, 900_000L};

    // Maximum VPN profile size (128 KB)
    static final int MAX_VPN_PROFILE_SIZE_BYTES = 1 << 17;

    // VPN network score
    private static final int VPN_DEFAULT_SCORE = 101;

    // Data stall recovery delays
    private static final long[] DATA_STALL_RECOVERY_DELAYS_MS =
            {1000L, 5000L, 30000L, 60000L, 120000L, 240000L, 480000L, 960000L};

    // Maximum MOBIKE recovery attempts
    private static final int MAX_MOBIKE_RECOVERY_ATTEMPT = 2;

    // Automatic keepalive interval
    public static final int AUTOMATIC_KEEPALIVE_DELAY_SECONDS = 30;
    // ...
}
```

### 35.6.3 VPN 类型（VPN Types）

Android 支持三种 VPN 实现方式：

**1. 第三方 VPN（VpnService API）**

应用继承 `VpnService` 并向内核请求一个 TUN 接口。所有匹配 VPN 路由规则的流量都会通过该接口重定向，应用在接口上对流量进行加密和隧道化。

```mermaid
sequenceDiagram
    participant App as VPN App
    participant FW as VpnService Framework
    participant VPN as Vpn.java
    participant CS as ConnectivityService
    participant Kernel as Kernel

    App->>FW: prepare()
    FW->>VPN: establish()
    VPN->>Kernel: Create TUN interface
    VPN->>Kernel: Configure routing
    VPN->>CS: Register NetworkAgent
    CS->>CS: Remap UID routing to VPN
    Note over Kernel: All matching traffic<br/>now flows through TUN
    App->>Kernel: Read from TUN fd
    App->>App: Encrypt + tunnel
    App->>Kernel: Send via underlying network
```

**2. 平台 VPN（IKEv2）**

对于 IKEv2 VPN，框架管理整个连接生命周期：

```java
// Source: frameworks/base/services/core/java/com/android/server/connectivity/Vpn.java
// IKE session management imports
import android.net.ipsec.ike.IkeSession;
import android.net.ipsec.ike.IkeSessionCallback;
import android.net.ipsec.ike.IkeSessionConfiguration;
import android.net.ipsec.ike.IkeSessionParams;
import android.net.ipsec.ike.IkeTunnelConnectionParams;
```

平台负责处理：

- IKE 协商（使用 EAP 或证书认证的 IKEv2）
- IPsec SA 管理
- 用于无缝网络切换的 MOBIKE
- 带指数退避的自动重试
- 数据停滞检测与恢复

**3. 传统 VPN（PPTP/L2TP）**

已弃用，但仍通过 `LegacyVpnInfo` 和 `VpnProfile` 类提供支持。

### 35.6.4 每应用 VPN（Per-App VPN）

ConnectivityService 可以将 VPN 流量限制到特定应用，或排除特定应用。这是通过 UID 范围（UID ranges）实现的：

```java
// Source: Vpn.java imports
import android.net.UidRangeParcel;
```

UID 范围通过 netd 的 `networkAddUidRanges()` 在 VPN 网络上配置。来自包含的 UID 的数据包会被设置防火墙标记（fwmark）以路由到 VPN 路由表。

### 35.6.5 始终开启 VPN（Always-On VPN）

始终开启 VPN 功能确保 VPN 始终处于活动状态。如果连接断开，流量会被阻止（锁定模式）或允许通过底层网络流通（非锁定模式）。

```java
// Source: Vpn.java
private static final String LOCKDOWN_ALLOWLIST_SETTING_NAME =
        Settings.Secure.ALWAYS_ON_VPN_LOCKDOWN_WHITELIST;
```

锁定 VPN（Lockdown VPN）的实现：

1. ConnectivityService 通过 `BLOCKED_REASON_LOCKDOWN_VPN` 阻止 VPN 的 UID 范围的所有流量
2. 只允许通过 VPN 接口的流量
3. 某些必要的系统应用可以加入白名单

### 35.6.6 VPN 网络代理（VPN Network Agent）

VPN 向 ConnectivityService 注册一个 `NetworkAgent`，通告包含以下特性的能力（capabilities）：

- `TRANSPORT_VPN`
- 从底层网络继承的能力（按流量计费、非漫游等）
- 底层网络信息，用于正确路由

```mermaid
graph TD
    subgraph "VPN Network"
        VPN_NA["VPN NetworkAgent<br/>TRANSPORT_VPN<br/>NET_CAPABILITY_INTERNET"]
    end

    subgraph "Underlying Networks"
        WIFI_NA["Wi-Fi NetworkAgent<br/>TRANSPORT_WIFI"]
        CELL_NA["Cellular NetworkAgent<br/>TRANSPORT_CELLULAR"]
    end

    VPN_NA -->|"Underlying"| WIFI_NA
    VPN_NA -.->|"Fallback"| CELL_NA
```

### 35.6.7 IKEv2 数据停滞恢复（IKEv2 Data Stall Recovery）

`Vpn` 类为 IKEv2 VPN 实现了复杂的数据停滞恢复机制：

```java
// Source: Vpn.java
// Data stall recovery timers: 1s, 5s, 30s, 1m, 2m, 4m, 8m, 16m
private static final long[] DATA_STALL_RECOVERY_DELAYS_MS =
        {1000L, 5000L, 30000L, 60000L, 120000L, 240000L, 480000L, 960000L};
// Maximum attempts to perform MOBIKE when the network is bad
private static final int MAX_MOBIKE_RECOVERY_ATTEMPT = 2;
```

恢复策略：

1. 前 2 次尝试：尝试 MOBIKE（IKEv2 移动性与多宿主）将会话迁移到不同路径
2. 后续尝试：完全重启会话，并采用指数退避
3. 如果所有恢复尝试均已用尽，则重复最后一个间隔

---
## 35.7 网络共享

### 35.7.1 架构概述

网络共享（Tethering）模块允许 Android 设备通过 USB、Wi-Fi 热点、蓝牙、以太网或 Wi-Fi Direct 与其他设备共享其互联网连接。

**模块根目录：** `packages/modules/Connectivity/Tethering/`

```mermaid
graph TD
    subgraph "Tethering Module"
        TM["TetheringManager<br/>(public API)"]
        TETHER["Tethering.java<br/>(main coordinator)"]
        IPS["IpServer<br/>(per-interface)"]
        UNM["UpstreamNetworkMonitor"]
        BPF_COORD["BpfCoordinator"]
        IPV6_COORD["IPv6TetheringCoordinator"]
        RAD["RouterAdvertisementDaemon"]
        DHCP_S["DHCP Server"]
    end

    subgraph "External Components"
        CS["ConnectivityService"]
        NETD["netd"]
        WIFI["Wi-Fi Service"]
        USB["USB Service"]
        BT["Bluetooth Service"]
    end

    subgraph "Kernel"
        NAT["NAT (iptables)"]
        BPF_K["BPF Offload"]
        FORWARDING["IP Forwarding"]
    end

    TM -->|Binder| TETHER
    TETHER --> IPS
    TETHER --> UNM
    TETHER --> BPF_COORD
    TETHER --> IPV6_COORD
    IPS --> RAD
    IPS --> DHCP_S
    UNM -->|"Monitor"| CS
    TETHER --> NETD
    TETHER --> WIFI
    TETHER --> USB
    TETHER --> BT
    IPS --> NAT
    BPF_COORD --> BPF_K
    IPS --> FORWARDING
```

### 35.7.2 网络共享（Tethering）类

`Tethering.java` 是所有网络共享操作的中心协调器。它管理已共享接口的生命周期，并在上游（提供互联网）和下游（面向客户端）网络之间进行协调。

**源文件：**
`packages/modules/Connectivity/Tethering/src/com/android/networkstack/tethering/Tethering.java`

```java
// Source: packages/modules/Connectivity/Tethering/src/com/android/networkstack/tethering/Tethering.java
// Supported tethering types:
// TETHERING_WIFI      - Wi-Fi hotspot
// TETHERING_USB       - USB tethering (RNDIS/NCM)
// TETHERING_BLUETOOTH - Bluetooth PAN
// TETHERING_WIFI_P2P  - Wi-Fi Direct tethering
// TETHERING_NCM       - USB NCM (Network Control Model)
// TETHERING_ETHERNET  - Ethernet tethering
// TETHERING_WIGIG     - WiGig (60 GHz)
// TETHERING_VIRTUAL   - Virtual tethering
```

### 35.7.3 网络共享类型

| 类型 | 接口 | 传输方式 | 使用场景 |
|------|-----------|-----------|----------|
| Wi-Fi | wlan0/1 | 802.11 | 移动热点 |
| USB RNDIS | rndis0 | USB | 有线连接至 PC |
| USB NCM | ncm0 | USB | 现代 USB 网络连接 |
| 蓝牙 | bt-pan | BT PAN | 低速共享 |
| 以太网 | eth0 | 以太网 | 汽车、电视 |
| Wi-Fi P2P | p2p0 | Wi-Fi Direct | 直接设备共享 |
| WiGig | wigig0 | 802.11ad | 高速 60 GHz |

### 35.7.4 IpServer：每个接口的管理

每个已共享接口由一个 `IpServer` 实例管理，该实例运行自己的状态机。

**源文件：**
`packages/modules/Connectivity/Tethering/src/android/net/ip/IpServer.java`

```mermaid
stateDiagram-v2
    [*] --> InitialState
    InitialState --> LocalHotspotState: LOCAL_ONLY request
    InitialState --> TetheredState: TETHERING request
    LocalHotspotState --> InitialState: Stop
    TetheredState --> InitialState: Stop
    TetheredState --> TetheredState: Upstream change

    state TetheredState {
        [*] --> ConfigureInterface
        ConfigureInterface --> RunDHCP: Start DHCP server
        RunDHCP --> SetupNAT: Configure NAT rules
        SetupNAT --> Active: Ready
        Active --> UpdateUpstream: Upstream changes
        UpdateUpstream --> Active: Reconfigure
    }
```

### 35.7.5 BPF 卸载

`BpfCoordinator` 管理基于 eBPF 的网络共享卸载，它绕过了 Linux 网络协议栈来处理转发的数据包，从而显著提高吞吐量并降低 CPU 使用率。

**源文件：**
`packages/modules/Connectivity/Tethering/src/com/android/networkstack/tethering/BpfCoordinator.java`

```java
// Source: packages/modules/Connectivity/Tethering/src/com/android/networkstack/tethering/BpfCoordinator.java
// BPF maps used for tethering offload:
import com.android.net.module.util.bpf.Tether4Key;
import com.android.net.module.util.bpf.Tether4Value;
import com.android.net.module.util.bpf.TetherStatsValue;
```

BPF 网络共享卸载的工作原理是在 eBPF 映射中安装转发规则：

```mermaid
graph LR
    subgraph "Without BPF Offload"
        A1["Downstream Packet"] --> B1["Kernel IP Stack"]
        B1 --> C1["iptables NAT"]
        C1 --> D1["Routing"]
        D1 --> E1["Upstream"]
    end

    subgraph "With BPF Offload"
        A2["Downstream Packet"] --> B2["BPF Program<br/>(TC ingress)"]
        B2 -->|"Lookup BPF map<br/>NAT + forward"| E2["Upstream"]
        B2 -.->|"Miss"| C2["Kernel IP Stack<br/>(slow path)"]
    end
```

eBPF 映射包含：

- **Tether4Key/Tether4Value**：IPv4 连接跟踪条目
- **TetherStatsValue**：每个接口的流量统计
- **Downstream/Upstream keys**：特定方向的转发规则

### 35.7.6 IPv6 网络共享

`IPv6TetheringCoordinator` 管理已共享客户端的 IPv6 前缀委派：

**源文件：**
`packages/modules/Connectivity/Tethering/src/com/android/networkstack/tethering/IPv6TetheringCoordinator.java`

IPv6 网络共享使用：

- **RouterAdvertisementDaemon**：向客户端发送路由器通告
- **DadProxy**：处理已共享设备的重复地址检测
- **NeighborPacketForwarder**：转发邻居发现消息

```mermaid
sequenceDiagram
    participant Client as Tethered Client
    participant IPS as IpServer
    participant RAD as RA Daemon
    participant Upstream as Upstream Network

    Upstream->>IPS: IPv6 prefix delegated
    IPS->>RAD: Configure prefix for advertisement
    RAD->>Client: Router Advertisement (prefix, DNS)
    Client->>Client: SLAAC: Generate IPv6 address
    Client->>IPS: IPv6 traffic
    IPS->>Upstream: Forward (BPF or kernel)
```

### 35.7.7 DHCP 服务器

网络共享模块包含自己的 DHCP 服务器，用于向网络共享客户端分配 IPv4 地址：

```java
// Source: packages/modules/Connectivity/Tethering/src/android/net/dhcp/DhcpServingParamsParcelExt.java
```

DHCP 服务器提供：

- 从配置的地址池分配 IPv4 地址
- 默认网关（网络共享设备自身）
- DNS 服务器配置（从上游转发）
- 租约管理与续期

### 35.7.8 上游网络监视器

`UpstreamNetworkMonitor` 跟踪可用的上游网络，并选择最佳网络为网络共享客户端提供互联网连接。它向 ConnectivityService 注册网络回调，并响应网络变化。

选择优先级（典型）：

1. 支持 DUN（专用上游网络）的蜂窝网络
2. Wi-Fi
3. 普通蜂窝网络
4. 以太网

### 35.7.9 NAT 配置

对于 IPv4 网络共享，netd 配置网络地址转换（NAT）规则：

```mermaid
graph LR
    CLIENT["Tethered Client<br/>192.168.49.x"] -->|"src: 192.168.49.2"| TETHER["Tethering Device"]
    TETHER -->|"NAT: src -> WAN IP"| UPSTREAM["Internet"]
    UPSTREAM -->|"NAT: dst -> 192.168.49.2"| TETHER
    TETHER -->|"dst: 192.168.49.2"| CLIENT
```

NAT 通过 netd 的网络共享控制器进行配置，该控制器在 nat/POSTROUTING 链中设置 iptables MASQUERADE 规则。

---
## 35.8 网络安全配置（Network Security Config）

### 35.8.1 概述

Android 的网络安全配置（Network Security Config）允许应用以声明式 XML 格式自定义其网络安全设置，包括证书固定（certificate pinning）、自定义信任锚（custom trust anchors）以及明文流量策略（cleartext traffic policies）。

**框架源码：**
`frameworks/base/packages/NetworkSecurityConfig/platform/src/android/security/net/config/`

### 35.8.2 XML 配置格式

应用在 `res/xml/network_security_config.xml` 中定义安全配置，并通过 `AndroidManifest.xml` 引用：

```xml
<!-- Example network_security_config.xml -->
<network-security-config>
    <!-- Base configuration applying to all connections -->
    <base-config cleartextTrafficPermitted="false">
        <trust-anchors>
            <certificates src="system" />
        </trust-anchors>
    </base-config>

    <!-- Per-domain configuration -->
    <domain-config>
        <domain includeSubdomains="true">example.com</domain>
        <pin-set expiration="2025-12-31">
            <pin digest="SHA-256">base64EncodedPin=</pin>
            <pin digest="SHA-256">backupPinBase64=</pin>
        </pin-set>
        <trust-anchors>
            <certificates src="system" />
            <certificates src="@raw/my_ca" />
        </trust-anchors>
    </domain-config>

    <!-- Debug overrides (only active in debug builds) -->
    <debug-overrides>
        <trust-anchors>
            <certificates src="user" />
        </trust-anchors>
    </debug-overrides>
</network-security-config>
```

### 35.8.3 NetworkSecurityConfig 类

`NetworkSecurityConfig` 类是安全配置的运行时表示：

**源文件：**
`frameworks/base/packages/NetworkSecurityConfig/platform/src/android/security/net/config/NetworkSecurityConfig.java`

```java
// Source: frameworks/base/packages/NetworkSecurityConfig/platform/src/android/security/net/config/NetworkSecurityConfig.java
public final class NetworkSecurityConfig {
    public static final boolean DEFAULT_CLEARTEXT_TRAFFIC_PERMITTED = true;
    public static final boolean DEFAULT_HSTS_ENFORCED = false;

    // Certificate Transparency verification for apps targeting after BAKLAVA
    @ChangeId
    @EnabledAfter(targetSdkVersion = Build.VERSION_CODES.BAKLAVA)
    static final long DEFAULT_ENABLE_CERTIFICATE_TRANSPARENCY = 407952621L;

    private final boolean mCleartextTrafficPermitted;
    private final boolean mHstsEnforced;
    private final boolean mCertificateTransparencyVerificationRequired;
    private final PinSet mPins;
    private final List<CertificatesEntryRef> mCertificatesEntryRefs;
    private Set<TrustAnchor> mAnchors;
    private NetworkSecurityTrustManager mTrustManager;
    // ...
}
```

### 35.8.4 XML 解析

`XmlConfigSource` 类负责解析 XML 配置并创建运行时 `NetworkSecurityConfig` 对象：

**源文件：**
`frameworks/base/packages/NetworkSecurityConfig/platform/src/android/security/net/config/XmlConfigSource.java`

```java
// Source: frameworks/base/packages/NetworkSecurityConfig/platform/src/android/security/net/config/XmlConfigSource.java
public class XmlConfigSource implements ConfigSource {
    private static final int CONFIG_BASE = 0;
    private static final int CONFIG_DOMAIN = 1;
    private static final int CONFIG_DEBUG = 2;

    private NetworkSecurityConfig mDefaultConfig;
    private NetworkSecurityConfig mLocalhostConfig;
    private Set<Pair<Domain, NetworkSecurityConfig>> mDomainMap;
    // ...
}
```

### 35.8.5 配置元素

| 元素（Element） | 描述（Description） |
|---------|-------------|
| `<base-config>` | 所有连接的默认配置 |
| `<domain-config>` | 按域（domain）覆盖 |
| `<debug-overrides>` | 仅调试构建的设置 |
| `<trust-anchors>` | 自定义 CA 证书 |
| `<certificates>` | 证书来源（`system`、`user`、`@raw/`） |
| `<pin-set>` | 带有过期时间的证书固定（certificate pinning） |
| `<pin>` | 单个固定（公钥的 SHA-256 摘要） |
| `cleartextTrafficPermitted` | 允许/禁止 HTTP |
| `<certificateTransparency>` | CT 验证要求 |

### 35.8.6 关键实现类

| 类（Class） | 角色（Role） |
|-------|------|
| `NetworkSecurityConfig` | 运行时配置表示 |
| `XmlConfigSource` | XML 解析器 |
| `ManifestConfigSource` | 从清单中读取配置引用 |
| `ApplicationConfig` | 按应用配置管理器 |
| `NetworkSecurityTrustManager` | 自定义 `X509TrustManager` |
| `RootTrustManager` | 信任链的根 |
| `PinSet` | 证书固定存储 |
| `CertificatesEntryRef` | 证书来源引用 |
| `SystemCertificateSource` | 系统 CA 存储 |
| `DirectoryCertificateSource` | 基于目录的 CA 来源 |

### 35.8.7 证书固定流程

```mermaid
sequenceDiagram
    participant App as Application
    participant TM as NetworkSecurityTrustManager
    participant Config as NetworkSecurityConfig
    participant PinSet as PinSet
    participant System as SystemCertificateSource

    App->>TM: TLS handshake
    TM->>Config: Get config for domain
    Config-->>TM: NetworkSecurityConfig
    TM->>System: Validate certificate chain
    System-->>TM: Chain valid
    TM->>PinSet: Check pins
    alt Pin matches
        PinSet-->>TM: Pin valid
        TM-->>App: Connection allowed
    else Pin mismatch
        PinSet-->>TM: Pin invalid
        TM-->>App: Connection rejected
    end
```

### 35.8.8 证书透明度（Certificate Transparency）

从 Android 16 开始，针对以最新 SDK 为目标的应用，证书透明度（CT）验证默认启用：

```java
// Source: NetworkSecurityConfig.java
@ChangeId
@EnabledAfter(targetSdkVersion = Build.VERSION_CODES.BAKLAVA)
static final long DEFAULT_ENABLE_CERTIFICATE_TRANSPARENCY = 407952621L;
```

Connectivity 模块中的 `CertificateTransparencyService` 负责管理 CT 日志列表更新和验证：

**源码目录：**
`packages/modules/Connectivity/networksecurity/service/src/com/android/server/net/ct/`

```xml
<!-- Example: enabling CT in network security config -->
<network-security-config>
  <base-config>
    <certificateTransparency enabled="true" />
  </base-config>
</network-security-config>
```

### 35.8.9 明文流量限制

默认情况下，Android 会阻止以 Android 9+ 为目标的应用使用明文（非 HTTPS）流量。netd 中的 `StrictController` 在网络级别强制执行此限制：

```
// Source: system/netd/server/Controllers.cpp
// StrictController is in the FILTER_OUTPUT chain:
static const std::vector<const char*> FILTER_OUTPUT = {
    OEM_IPTABLES_FILTER_OUTPUT,
    FirewallController::LOCAL_OUTPUT,
    StrictController::LOCAL_OUTPUT,    // <-- cleartext enforcement
    BandwidthController::LOCAL_OUTPUT,
};
```

### 35.8.10 Android 17 已弃用 usesCleartextTraffic 清单标志

清单属性 `android:usesCleartextTraffic` 是较旧、较粗粒度的控制方式：`<application>` 上的一个布尔值，当应用未自带 XML 配置时，运行时将其合并到默认的 `NetworkSecurityConfig` 中。Android 17（`CINNAMON_BUN`，API 37）开始弃用该属性，转而推荐使用网络安全配置 XML。

该变更通过兼容性变更和 aconfig 标志实现。`network_security` 标志 `deprecate_uses_cleartext_traffic2`（`frameworks/base/core/java/android/security/flags.aconfig`）的描述为“对于目标 SDK 版本 C+ 的应用，XML 应用标志 usesCleartextTraffic 将被忽略”。相应的 `@ChangeId` 位于 `ManifestConfigSource` 中：

```java
// frameworks/base/packages/NetworkSecurityConfig/platform/src/android/security/net/config/ManifestConfigSource.java
@ChangeId
@Disabled
static final long DEPRECATE_USES_CLEARTEXT_TRAFFIC = 415007211L;
```

当配置源为没有 XML 的应用构建默认配置时，它会读取清单标志，然后如果变更和 aconfig 标志都启用，则将其清零：

```java
boolean usesCleartextTraffic =
        (mApplicationInfo.flags & ApplicationInfo.FLAG_USES_CLEARTEXT_TRAFFIC) != 0
        && !mApplicationInfo.isInstantApp();
if (CompatChanges.isChangeEnabled(DEPRECATE_USES_CLEARTEXT_TRAFFIC) &&
    deprecateUsesCleartextTraffic2()) {
    usesCleartextTraffic = false;
}
```

对于受影响的应用，无论清单属性声明的值是什么，都将被视为 `false`。如果应用仍需要对特定主机使用明文，则必须在网络安全配置中明确声明（为这些主机添加 `<domain-config cleartextTrafficPermitted="true">`），这是弃用机制推动应用转向的粒度更细、更可审计的方案。`DEFAULT_CLEARTEXT_TRAFFIC_PERMITTED` 本身保持不变（仍为 `true`），因此下表中按目标 SDK 默认禁止的行为适用于既未提供清单标志也未提供 XML 配置的应用。

### 35.8.11 按目标 SDK 的默认安全行为

| 目标 SDK（Target SDK） | 明文（Cleartext） | 用户 CA（User CAs） | 要求 CT（CT Required） |
|-----------|-----------|----------|------------|
| < 24（Android 7） | 允许 | 受信任 | 否 |
| 24-27 | 允许 | 不受信任 | 否 |
| 28+（Android 9） | 禁止 | 不受信任 | 否 |
| 36+（BAKLAVA） | 禁止 | 不受信任 | 是（默认） |
| 37+（CINNAMON_BUN） | 禁止 | 不受信任 | 是；忽略 `usesCleartextTraffic` 清单标志 |

---
## 35.9 NetworkStack 模块

### 35.9.1 概述

NetworkStack Mainline 模块处理 IP 配置、网络验证（Captive Portal 检测）和 DHCP。它作为一个独立进程（`com.android.networkstack`）运行，拥有 `NETWORK_STACK` 权限，将这些关键功能与系统其他部分隔离开来。

**模块根目录：** `packages/modules/NetworkStack/`

```mermaid
graph TD
    subgraph "NetworkStack Module"
        NM["NetworkMonitor"]
        IPC["IpClient"]
        DHCP["DHCP Client"]
        CPD["Captive Portal Detection"]
        DS["Data Stall Detection"]
        IPMS["IpMemoryStore"]
    end

    subgraph "ConnectivityService"
        CS["ConnectivityService"]
        NA["NetworkAgent"]
    end

    subgraph "Network"
        PORTAL["Captive Portal"]
        INTERNET["Internet"]
        DHCP_SRV["DHCP Server"]
    end

    CS -->|"Create monitor"| NM
    NM -->|"Validation result"| CS
    NA --> IPC
    IPC --> DHCP
    DHCP --> DHCP_SRV
    NM --> CPD
    NM --> DS
    CPD --> PORTAL
    CPD --> INTERNET
    NM --> IPMS
```

### 35.9.2 NetworkMonitor：网络验证

`NetworkMonitor` 是一个状态机，通过探测互联网端点来验证网络连通性。它可以检测 Captive Portal、部分连通性和数据停滞（Data Stall）。

**源文件：** `packages/modules/NetworkStack/src/com/android/server/connectivity/NetworkMonitor.java`

```java
// Source: packages/modules/NetworkStack/src/com/android/server/connectivity/NetworkMonitor.java
public class NetworkMonitor extends StateMachine {
    // Validation probe types
    // NETWORK_VALIDATION_PROBE_DNS      - DNS resolution test
    // NETWORK_VALIDATION_PROBE_HTTP     - HTTP probe (generate_204)
    // NETWORK_VALIDATION_PROBE_HTTPS    - HTTPS probe
    // NETWORK_VALIDATION_PROBE_FALLBACK - Fallback URL probe
    // NETWORK_VALIDATION_PROBE_PRIVDNS  - Private DNS validation
    // ...
}
```

验证状态机：

```mermaid
stateDiagram-v2
    [*] --> DefaultState

    state DefaultState {
        [*] --> MaybeNotifyState
        MaybeNotifyState --> EvaluatingState: Start validation
        EvaluatingState --> ValidatedState: All probes pass
        EvaluatingState --> CaptivePortalState: Portal detected
        EvaluatingState --> WaitingForNextProbeState: Probe failed
        WaitingForNextProbeState --> EvaluatingState: Retry timer
        CaptivePortalState --> EvaluatingState: User dismissed portal
        ValidatedState --> EvaluatingState: Re-validation needed
    }

    state EvaluatingState {
        [*] --> ProbeHTTPS
        ProbeHTTPS --> ProbeHTTP: In parallel
        ProbeHTTPS --> ProbeDNS: In parallel
        ProbeDNS --> CheckResults
        ProbeHTTP --> CheckResults
        ProbeHTTPS --> CheckResults
    }
```

### 35.9.3 验证探测

NetworkMonitor 执行多种类型的探测来确定网络状态：

| 探测类型 | URL/方法 | 目的 |
|-------|-----------|---------|
| HTTP | `http://connectivitycheck.gstatic.com/generate_204` | 检测 Captive Portal |
| HTTPS | `https://www.google.com/generate_204` | 验证 TLS 工作正常 |
| DNS | 对探测主机名进行 A/AAAA 查询 | 验证 DNS 解析 |
| 备用 | 可配置的备用 URL | 替代探测 |
| 私有 DNS | 探测私有 DNS 主机名 | 验证 DoT/DoH |

```java
// Source: NetworkMonitor.java imports showing probe constants
import static com.android.networkstack.util.NetworkStackUtils.CAPTIVE_PORTAL_HTTPS_URL;
import static com.android.networkstack.util.NetworkStackUtils.CAPTIVE_PORTAL_HTTP_URL;
import static com.android.networkstack.util.NetworkStackUtils.CAPTIVE_PORTAL_FALLBACK_URL;
import static com.android.networkstack.util.NetworkStackUtils.CAPTIVE_PORTAL_OTHER_FALLBACK_URLS;
import static com.android.networkstack.util.NetworkStackUtils.CAPTIVE_PORTAL_OTHER_HTTPS_URLS;
import static com.android.networkstack.util.NetworkStackUtils.CAPTIVE_PORTAL_OTHER_HTTP_URLS;
```

### 35.9.4 Captive Portal 检测

Captive Portal 检测通过将 HTTP 响应与预期值进行比较来工作：

```mermaid
flowchart TD
    START["Send HTTP GET to<br/>connectivitycheck.gstatic.com/generate_204"]
    R204["Response: 204 No Content"]
    R302["Response: 302/301 Redirect"]
    R200["Response: 200 with content"]
    TIMEOUT["Timeout / DNS failure"]

    VALIDATED["Network VALIDATED"]
    PORTAL["CAPTIVE PORTAL<br/>Show sign-in notification"]
    PARTIAL["PARTIAL CONNECTIVITY"]
    INVALID["INVALID / Retry"]

    START --> R204
    START --> R302
    START --> R200
    START --> TIMEOUT

    R204 --> VALIDATED
    R302 --> PORTAL
    R200 -->|"Content != expected"| PORTAL
    R200 -->|"Content matches"| VALIDATED
    TIMEOUT --> INVALID
```

当检测到 Captive Portal 时：

1. NetworkMonitor 报告 `NETWORK_TEST_RESULT_INVALID` 并附带重定向 URL
2. ConnectivityService 将 `NET_CAPABILITY_CAPTIVE_PORTAL` 添加到该网络
3. 向用户显示一条通知
4. 用户点击通知，看到 Portal 登录页面
5. 登录后，NetworkMonitor 重新验证

### 35.9.5 数据停滞检测

NetworkMonitor 还通过两种机制检测已验证网络上的数据停滞：

**基于 DNS 的检测：**

```java
// Source: NetworkMonitor.java imports
import static android.net.util.DataStallUtils.DATA_STALL_EVALUATION_TYPE_DNS;
import static android.net.util.DataStallUtils.DEFAULT_CONSECUTIVE_DNS_TIMEOUT_THRESHOLD;
```

如果连续 DNS 查询超时超过阈值，则报告数据停滞。

**基于 TCP 的检测：**

```java
import static android.net.util.DataStallUtils.DATA_STALL_EVALUATION_TYPE_TCP;
import static android.net.util.DataStallUtils.DEFAULT_TCP_POLLING_INTERVAL_MS;
```

TCP 指标（丢包率、重传计数）会定期轮询。如果失败率超过阈值，则检测到数据停滞。

```mermaid
graph TD
    subgraph "DNS Stall Detection"
        DNS_Q["DNS Queries"] --> DNS_T["Track timeouts"]
        DNS_T -->|"Consecutive timeouts<br/>> threshold"| STALL_DNS["Data Stall!"]
    end

    subgraph "TCP Stall Detection"
        TCP_P["Poll TCP metrics<br/>(every N seconds)"] --> TCP_A["Analyze"]
        TCP_A -->|"Packet fail rate<br/>> threshold"| STALL_TCP["Data Stall!"]
    end

    STALL_DNS --> REPORT["Report to<br/>ConnectivityService"]
    STALL_TCP --> REPORT
    REPORT --> CS_ACTION["CS: Notify apps via<br/>ConnectivityDiagnosticsManager"]
```

### 35.9.6 IpClient：IP 配置

`IpClient`（原名 `IpManager`）处理网络接口的 IP 配置生命周期。它管理：

- 用于 IPv4 地址分配的 DHCP 客户端
- IPv6 SLAAC（无状态地址自动配置）
- 路由器发现
- 邻居发现
- APF（Android 数据包过滤器）程序安装（参见 §35.30）

IP 配置流程：

```mermaid
sequenceDiagram
    participant WF as Wi-Fi Framework
    participant IPC as IpClient
    participant DHCP as DHCP Client
    participant SLAAC as IPv6 SLAAC
    participant Server as DHCP Server
    participant Router as Router

    WF->>IPC: startProvisioning(config)
    par IPv4 Provisioning
        IPC->>DHCP: Start DHCP discovery
        DHCP->>Server: DHCPDISCOVER
        Server->>DHCP: DHCPOFFER
        DHCP->>Server: DHCPREQUEST
        Server->>DHCP: DHCPACK
        DHCP->>IPC: IPv4 address assigned
    and IPv6 Provisioning
        IPC->>SLAAC: Listen for RAs
        Router->>SLAAC: Router Advertisement
        SLAAC->>IPC: IPv6 address (SLAAC)
    end
    IPC->>WF: onProvisioningSuccess(linkProperties)
```

### 35.9.7 IpMemoryStore

`IpMemoryStore` 持久化跨连接的网络相关数据，实现更快的重连和更智能的网络选择：

- **L2 密钥映射**：将 L2（MAC/BSSID）信息映射到存储的数据
- **网络属性**：存储之前分配的地址、DNS 服务器
- **Blob 存储**：网络元数据的通用键值存储
- **过期管理**：自动清理过期条目

### 35.9.8 模块隔离

NetworkStack 模块在自己的进程中运行，具有特定的权限：

```mermaid
graph TD
    subgraph "system_server Process"
        CS["ConnectivityService"]
    end

    subgraph "NetworkStack Process"
        NS["NetworkStackService"]
        NM["NetworkMonitor"]
        IPC["IpClient"]
    end

    CS <-->|"AIDL IPC<br/>INetworkMonitor<br/>IIpClient"| NS

    classDef server fill:#e1f5fe
    classDef stack fill:#f3e5f5
    class CS server
    class NS,NM,IPC stack
```

这种进程隔离提供了：

- **安全性**：网络验证代码以受限权限运行
- **可更新性**：模块可以独立更新
- **稳定性**：NetworkStack 的崩溃不会导致 system_server 宕机
- **可测试性**：更容易进行隔离测试
## 35.10 VCN（虚拟运营商网络）

虚拟运营商网络（Virtual Carrier Network, VCN）子系统通过任意可用传输（蜂窝网络或 Wi-Fi）提供运营商级 IPsec 隧道，并将结果作为单一、无缝的移动网络呈现给平台其他部分。传统 VPN 服务于用户隐私，而 VCN 服务于*运营商*：移动运营商可以配置设备，将所有流量封装在 IKEv2/IPsec 隧道中，回传至运营商网关，从而有效创建一个跟随用户跨物理传输的"虚拟"运营商网络。

### 35.10.1 动机与设计目标

部署 Wi-Fi 分流（ePDG）或私有网络的运营商需要一种机制，将用户流量从设备安全地隧道传输到运营商网关，无论设备处于 Wi-Fi、蜂窝网络还是在两者之间切换。VCN 提供：

1. **面向运营商的隧道**：与用户 VPN 不同，VCN 隧道与运营商订阅组绑定。只有运营商的预配置应用（拥有运营商权限）才能安装 VCN 配置。
2. **无缝移动性**：当底层传输发生变化（例如从 Wi-Fi 切换到蜂窝网络）时，VCN 通过 MOBIKE（RFC 4555）迁移 IKE/IPsec 会话，避免应用可见的 TCP 连接重置。
3. **安全模式回退**：如果在超时时间内无法建立隧道，VCN 会回退到"安全模式"——暴露原始底层网络，确保设备不会完全失去连接。
4. **按能力连接网关**：单个 VCN 实例可以管理多个网关连接，每个连接服务于不同的 `NetworkCapabilities`（例如一个用于 INTERNET，另一个用于 DUN/网络共享）。

### 35.10.2 架构

**模块根目录：** `packages/modules/Connectivity/Vcn/`

VCN 子系统组织为四个主要类，每个类处于不同的粒度级别：

```mermaid
graph TD
    subgraph "VCN Management Layer"
        VCNMS["VcnManagementService<br/>(IVcnManagementService.Stub)"]
        TST["TelephonySubscriptionTracker"]
    end

    subgraph "VCN Instance Layer"
        VCN["Vcn<br/>(per subscription group)"]
        VNP["VcnNetworkProvider"]
    end

    subgraph "Gateway Connection Layer"
        GW1["VcnGatewayConnection #1<br/>(INTERNET)"]
        GW2["VcnGatewayConnection #2<br/>(DUN)"]
    end

    subgraph "Route Selection Layer"
        UNC1["UnderlyingNetworkController"]
        UNE1["UnderlyingNetworkEvaluator"]
        NPC["NetworkPriorityClassifier"]
    end

    subgraph "Tunnel Layer"
        IKE["IkeSession<br/>(IKEv2 + IPsec)"]
        NA["VCN NetworkAgent"]
        TUN["IPsec Tunnel Interface"]
    end

    subgraph "Underlying Transports"
        WIFI["Wi-Fi Network"]
        CELL["Cellular Network"]
    end

    VCNMS -->|"Creates per sub-group"| VCN
    VCNMS --> TST
    TST -->|"Subscription snapshots"| VCNMS
    VCN --> VNP
    VNP -->|"NetworkRequest routing"| VCN
    VCN -->|"Creates per capability"| GW1
    VCN -->|"Creates per capability"| GW2
    GW1 --> UNC1
    UNC1 --> UNE1
    UNC1 --> NPC
    UNE1 -->|"Monitors"| WIFI
    UNE1 -->|"Monitors"| CELL
    GW1 --> IKE
    IKE --> TUN
    GW1 --> NA
    NA -->|"Registered with"| CS["ConnectivityService"]
```

AOSP 源码中的层次结构精确描述了这一点：

```
// Source: packages/modules/Connectivity/Vcn/service-b/src/com/android/server/VcnManagementService.java
// Lines 115-163 (ASCII art from the source comment)

VcnManagementService --1:1--> TelephonySubscriptionTracker
        |
     1:N Creates when config present, subscription group active,
        and providing app is carrier privileged
        |
        v
       Vcn -- manages GatewayConnection lifecycles based on
              fulfillable NetworkRequests and overall safe-mode
        |
     1:N Creates to fulfill NetworkRequests
        |
        v
  VcnGatewayConnection -- manages a single IKEv2 tunnel session
        and NetworkAgent, handles mobility events
        |
     1:1 Creates upon instantiation
        |
        v
  UnderlyingNetworkController -- manages underlying physical
        networks, filing requests to bring them up
```

### 35.10.3 VcnManagementService

`VcnManagementService` 是顶层系统服务，向 `ServiceManager` 注册，并通过 `VcnManager` 访问。它负责：

- **配置持久化**：VCN 配置以 XML 形式存储在 `/data/system/vcn/configs.xml` 中，重启后仍然保留。
- **运营商权限强制执行**：只有具有订阅组运营商权限的应用才能设置或清除 VCN 配置。
- **Vcn 生命周期管理**：当订阅组变为活动/非活动时，创建和销毁 `Vcn` 实例。
- **底层网络策略**：向 `ConnectivityService` 提供 `VcnUnderlyingNetworkPolicy`，控制底层网络是否标记为 `NOT_VCN_MANAGED`。

```java
// Source: packages/modules/Connectivity/Vcn/service-b/src/com/android/server/VcnManagementService.java
public class VcnManagementService extends IVcnManagementService.Stub {
    // Configs stored persistently
    static final String VCN_CONFIG_FILE =
            new File(Environment.getDataDirectory(),
                "system/vcn/configs.xml").getPath();

    // Grace period before tearing down if carrier privileges are lost
    static final long CARRIER_PRIVILEGES_LOST_TEARDOWN_DELAY_MS =
            TimeUnit.SECONDS.toMillis(30);

    // Wi-Fi is restricted by default (must go through VCN tunnel)
    private static final Set<Integer> RESTRICTED_TRANSPORTS_DEFAULT =
            Collections.singleton(TRANSPORT_WIFI);
    // ...
}
```

### 35.10.4 TelephonySubscriptionTracker

`TelephonySubscriptionTracker` 对订阅变更事件进行去噪处理，并向 `VcnManagementService` 提供活动订阅组的稳定快照。当满足以下条件时，订阅组被视为"活动且就绪"：

1. 至少一个包含的订阅 ID 已加载运营商配置（`CarrierConfigManager.isConfigForIdentifiedCarrier()` 返回 true）。
2. 根据 `SubscriptionManager`，订阅被列为活动状态。

```java
// Source: packages/modules/Connectivity/Vcn/service-b/src/com/android/server/vcn/TelephonySubscriptionTracker.java
public class TelephonySubscriptionTracker extends BroadcastReceiver {
    // Maps slot IDs to ready subscription IDs
    private final Map<Integer, Integer> mReadySubIdsBySlotId = new HashMap<>();
    // ...
}
```

### 35.10.5 Vcn 类

每个 `Vcn` 实例管理单个订阅组的所有 `VcnGatewayConnection`。它充当 `Handler`，处理配置更新、网络请求、订阅变更、安全模式转换和移动数据开关等消息。

```java
// Source: packages/modules/Connectivity/Vcn/service-b/src/com/android/server/vcn/Vcn.java
public class Vcn extends Handler {
    // VCN network score -- must beat raw underlying networks
    private static final int VCN_LEGACY_SCORE_INT = 52;

    // Capabilities requiring mobile data to be enabled
    private static final List<Integer> CAPS_REQUIRING_MOBILE_DATA =
            Arrays.asList(NET_CAPABILITY_INTERNET, NET_CAPABILITY_DUN);

    // Map of active gateway connections
    private final Map<VcnGatewayConnectionConfig, VcnGatewayConnection>
            mVcnGatewayConnections = new HashMap<>();

    // Status tracking: ACTIVE, SAFE_MODE, or INACTIVE
    private volatile int mCurrentStatus = VCN_STATUS_CODE_ACTIVE;
}
```

`Vcn` 处理的关键消息类型：

| 消息 | 触发条件 |
|------|----------|
| `MSG_EVENT_CONFIG_UPDATED` | 运营商应用更新了 VCN 配置 |
| `MSG_EVENT_NETWORK_REQUESTED` | 来自 `VcnNetworkProvider` 的新 `NetworkRequest` |
| `MSG_EVENT_SUBSCRIPTIONS_CHANGED` | 订阅快照发生变化 |
| `MSG_EVENT_GATEWAY_CONNECTION_QUIT` | 网关连接已拆除 |
| `MSG_EVENT_SAFE_MODE_STATE_CHANGED` | 安全模式定时器触发或清除 |
| `MSG_EVENT_MOBILE_DATA_TOGGLED` | 用户切换移动数据 |

### 35.10.6 VcnGatewayConnection 状态机

`VcnGatewayConnection` 是 VCN 子系统的核心——一个管理单个 IKEv2/IPsec 隧道及其对应 `NetworkAgent` 的 `StateMachine`。该状态机包含五个状态：

```mermaid
stateDiagram-v2
    [*] --> DisconnectedState
    DisconnectedState --> ConnectingState : Underlying network available
    ConnectingState --> ConnectedState : IKE session negotiated
    ConnectingState --> DisconnectingState : Error occurred
    ConnectingState --> RetryTimeoutState : Retriable error
    ConnectedState --> DisconnectingState : Teardown or error
    ConnectedState --> RetryTimeoutState : Retriable error
    DisconnectingState --> RetryTimeoutState : Has underlying network
    DisconnectingState --> DisconnectedState : No underlying network
    RetryTimeoutState --> ConnectingState : Retry timer expired
    RetryTimeoutState --> DisconnectingState : Teardown requested
```

状态机处理的关键事件：

```java
// Source: packages/modules/Connectivity/Vcn/service-b/src/com/android/server/vcn/VcnGatewayConnection.java
// Selected event constants
private static final int EVENT_UNDERLYING_NETWORK_CHANGED = 1;
private static final int EVENT_RETRY_TIMEOUT_EXPIRED = 2;
private static final int EVENT_SESSION_LOST = 3;
private static final int EVENT_SESSION_CLOSED = 4;
private static final int EVENT_TRANSFORM_CREATED = 5;
private static final int EVENT_SETUP_COMPLETED = 6;
```

关键超时控制行为：

| 超时 | 值 | 目的 |
|------|-----|------|
| `NETWORK_LOSS_DISCONNECT_TIMEOUT` | 30 秒 | 底层网络丢失后，拆除隧道前的宽限期 |
| `TEARDOWN_TIMEOUT` | 5 秒 | 等待 IKE 会话关闭的最大时间 |
| `SAFEMODE_TIMEOUT` | 30 秒 | 如果隧道无法建立，进入安全模式前的时间 |

### 35.10.7 底层网络选择

`UnderlyingNetworkController` 评估可用的物理网络（蜂窝网络、Wi-Fi），并选择最佳网络用于隧道。选择基于运营商定义的优先级模板：

```java
// Source: packages/modules/Connectivity/Vcn/service-b/src/com/android/server/vcn/routeselection/UnderlyingNetworkController.java
public class UnderlyingNetworkController {
    // Tracks all underlying networks with their evaluators
    private final Map<Network, UnderlyingNetworkEvaluator>
            mUnderlyingNetworkRecords = new ArrayMap<>();

    // Separate callbacks for Wi-Fi and cell bring-up
    private final List<NetworkCallback> mCellBringupCallbacks = new ArrayList<>();
    private NetworkCallback mWifiBringupCallback;
    // Wi-Fi RSSI threshold callbacks for entry/exit hysteresis
    private NetworkCallback mWifiEntryRssiThresholdCallback;
    private NetworkCallback mWifiExitRssiThresholdCallback;
}
```

`NetworkPriorityClassifier` 实现优先级逻辑。运营商配置 `VcnUnderlyingNetworkTemplate` 对象（蜂窝模板或 Wi-Fi 模板），匹配条件包括：

- **蜂窝网络**：漫游状态、机会性标志、归属/漫游 PLMN
- **Wi-Fi**：SSID、RSSI 阈值（带进入/退出迟滞）

### 35.10.8 安全模式

安全模式是 VCN 的关键可靠性机制。如果 `VcnGatewayConnection` 在 `SAFEMODE_TIMEOUT_SECONDS`（30 秒）内无法建立隧道，整个 `Vcn` 实例将进入安全模式：

1. 底层网络不再被标记为受限（`NET_CAPABILITY_NOT_VCN_MANAGED` 能力恢复）。
2. 应用可以直接访问原始底层网络。
3. VCN 继续在后台尝试建立隧道。
4. 一旦隧道重新建立，VCN 退出安全模式。

这确保配置错误或不可达的运营商网关不会让设备失去网络连接。

### 35.10.9 VcnNetworkProvider

`VcnNetworkProvider` 以 `NetworkProvider` 身份向 `ConnectivityService` 注册，并将传入的 `NetworkRequest` 路由到相应的 `Vcn` 实例。它构建一个能力过滤器，匹配蜂窝类型的请求：

```java
// Source: packages/modules/Connectivity/Vcn/service-b/src/com/android/server/vcn/VcnNetworkProvider.java
private NetworkCapabilities buildCapabilityFilter() {
    final NetworkCapabilities.Builder builder =
            new NetworkCapabilities.Builder()
                    .addTransportType(TRANSPORT_CELLULAR)
                    .addCapability(NET_CAPABILITY_TRUSTED)
                    .addCapability(NET_CAPABILITY_NOT_RESTRICTED)
                    .addCapability(NET_CAPABILITY_NOT_VPN)
                    .addCapability(NET_CAPABILITY_NOT_VCN_MANAGED);
    for (int cap : VcnGatewayConnectionConfig.ALLOWED_CAPABILITIES) {
        builder.addCapability(cap);
    }
    return builder.build();
}
```

### 35.10.10 与 ConnectivityService 的集成

从 `ConnectivityService` 的角度看，VCN 隧道表现为一个常规的蜂窝 `NetworkAgent`。关键区别在于 `NOT_VCN_MANAGED` 能力：

- **底层网络**（原始 Wi-Fi/蜂窝）在 VCN 活动时被标记为*缺少* `NOT_VCN_MANAGED`，从而对大多数应用不可见。
- **VCN NetworkAgent** 携带 `NOT_VCN_MANAGED`，因此满足正常的 `NetworkRequest`。
- 在安全模式下，底层网络重新获得 `NOT_VCN_MANAGED`。

```mermaid
sequenceDiagram
    participant App as Application
    participant CM as ConnectivityManager
    participant CS as ConnectivityService
    participant VNP as VcnNetworkProvider
    participant VCN as Vcn
    participant GW as VcnGatewayConnection
    participant IKE as IkeSession
    participant UNC as UnderlyingNetworkController

    App->>CM: requestNetwork(INTERNET)
    CM->>CS: NetworkRequest
    CS->>VNP: onNetworkNeeded()
    VNP->>VCN: handleNetworkRequested()
    VCN->>GW: create VcnGatewayConnection
    GW->>UNC: start monitoring transports
    UNC-->>GW: underlying network selected
    GW->>IKE: openSession(IkeSessionParams)
    IKE-->>GW: onChildTransformCreated()
    GW->>GW: apply IPsec transforms to tunnel
    GW->>CS: register VCN NetworkAgent
    CS-->>App: onAvailable(VCN network)
```

### 35.10.11 关键源文件

| 类 | 路径 | 行数 |
|-----|------|------|
| VcnManagementService | `packages/modules/Connectivity/Vcn/service-b/src/com/android/server/VcnManagementService.java` | 1,551 |
| Vcn | `packages/modules/Connectivity/Vcn/service-b/src/com/android/server/vcn/Vcn.java` | 791 |
| VcnGatewayConnection | `packages/modules/Connectivity/Vcn/service-b/src/com/android/server/vcn/VcnGatewayConnection.java` | 3,122 |
| VcnNetworkProvider | `packages/modules/Connectivity/Vcn/service-b/src/com/android/server/vcn/VcnNetworkProvider.java` | ~200 |
| UnderlyingNetworkController | `packages/modules/Connectivity/Vcn/service-b/src/com/android/server/vcn/routeselection/UnderlyingNetworkController.java` | ~400 |
| TelephonySubscriptionTracker | `packages/modules/Connectivity/Vcn/service-b/src/com/android/server/vcn/TelephonySubscriptionTracker.java` | ~350 |
| NetworkPriorityClassifier | `packages/modules/Connectivity/Vcn/service-b/src/com/android/server/vcn/routeselection/NetworkPriorityClassifier.java` | ~300 |
## 35.11 Thread 网络（Thread Network）

Thread 是一个基于 IPv6 的网状网络协议，专为低功耗 IoT（物联网）设备设计，构建于 IEEE 802.15.4 无线电标准之上。Android 的 Thread 实现作为 Connectivity Mainline 模块的一部分加入，使 Android 设备能够充当 Thread 边界路由器（Thread Border Router）——将 Thread 网状网络桥接到更广泛的 IP 基础设施（Wi-Fi/以太网）。

### 35.11.1 什么是 Thread？

Thread 是一种低功耗、低延迟的网状网络协议，由 Thread 组织（Thread Group）标准化。主要特性：

- **IEEE 802.15.4**：使用 2.4 GHz 频段，传输速率为 250 kbps，信道页面 0（信道 11-26）。
- **原生 IPv6**：每个 Thread 设备都获得一个全局可路由的 IPv6 地址；无需 NAT 或应用层网关。
- **网状拓扑**：设备自组织成网状结构，路由器（Router）负责转发数据包，单个领导者（Leader）协调网络。
- **低功耗**：终端设备（子节点，Child）可长时间休眠，将数据包缓冲委托给其父路由器（Parent Router）。
- **Thread 1.3**：当前版本，支持服务注册协议（Service Registration Protocol, SRP）、多播和用于 IPv4 连接的 NAT64 等功能。

Thread 网络中的设备角色：

| 角色 | 描述 |
|------|------|
| 领导者（Leader） | 被选举出的路由器，管理路由器 ID 分配和网络数据 |
| 路由器（Router） | 完整参与节点，转发数据包并可充当子节点的父节点 |
| 子节点（Child） | 与父路由器关联的终端设备；可休眠以节省电量 |
| 边界路由器（Border Router） | 能够连接到外部 IP 网络（Wi-Fi/以太网）的路由器 |
| 分离（Detached） | 当前不属于任何 Thread 分区的设备 |

### 35.11.2 架构

**模块根目录：** `packages/modules/Connectivity/thread/`

Android 的 Thread 实现涵盖三个层次：

```mermaid
graph TD
    subgraph "Framework Layer"
        TNM["ThreadNetworkManager<br/>(@SystemService)"]
        TNC["ThreadNetworkController"]
        AOD["ActiveOperationalDataset"]
    end

    subgraph "Service Layer"
        TNS["ThreadNetworkService<br/>(IThreadNetworkManager.Stub)"]
        TNCS["ThreadNetworkControllerService<br/>(IThreadNetworkController.Stub)"]
        TNF["ThreadNetworkFactory"]
        TNCC["ThreadNetworkCountryCode"]
    end

    subgraph "Native Layer"
        OTD["ot-daemon<br/>(OpenThread daemon)"]
        OT["OpenThread Stack"]
        TUN["TUN Interface<br/>(thread-wpan0)"]
        IEEE["IEEE 802.15.4 Radio"]
    end

    subgraph "Connectivity Integration"
        CS["ConnectivityService"]
        NA["NetworkAgent<br/>(TRANSPORT_THREAD)"]
        MDNS["NsdPublisher<br/>(mDNS/SRP)"]
    end

    TNM --> TNC
    TNC -->|Binder| TNCS
    TNCS --> OTD
    OTD --> OT
    OT --> TUN
    OT --> IEEE
    TNCS --> NA
    NA --> CS
    TNCS --> MDNS
    TNS --> TNCS
    TNF --> CS
```

### 35.11.3 ThreadNetworkManager 和 ThreadNetworkController

`ThreadNetworkManager` 是公开的 `@SystemApi` 入口点，注册为 `thread_network` 系统服务。它提供对 `ThreadNetworkController` 实例的访问——目前每台设备只有一个控制器：

```java
// Source: packages/modules/Connectivity/thread/framework/java/android/net/thread/ThreadNetworkManager.java
@SystemService(ThreadNetworkManager.SERVICE_NAME)
public final class ThreadNetworkManager {
    public static final String SERVICE_NAME = "thread_network";
    public static final String FEATURE_NAME =
            "android.hardware.thread_network";

    @NonNull
    public List<ThreadNetworkController> getAllThreadNetworkControllers() {
        return mUnmodifiableControllerServices;
    }
}
```

`ThreadNetworkController` 公开完整的 Thread 控制平面：

```java
// Source: packages/modules/Connectivity/thread/framework/java/android/net/thread/ThreadNetworkController.java
public final class ThreadNetworkController {
    // Device roles
    public static final int DEVICE_ROLE_STOPPED = 0;
    public static final int DEVICE_ROLE_DETACHED = 1;
    public static final int DEVICE_ROLE_CHILD = 2;
    public static final int DEVICE_ROLE_ROUTER = 3;
    public static final int DEVICE_ROLE_LEADER = 4;

    // Radio states
    public static final int STATE_DISABLED = 0;
    public static final int STATE_ENABLED = 1;
    public static final int STATE_DISABLING = 2;

    // Thread version
    public static final int THREAD_VERSION_1_3 = 4;
}
```

控制器上的关键 API：

| 方法 | 权限 | 描述 |
|--------|------------|-------------|
| `setEnabled()` | `THREAD_NETWORK_PRIVILEGED` | 启用/禁用 Thread 无线电（重启后持久化） |
| `join()` | `THREAD_NETWORK_PRIVILEGED` | 使用操作数据集（Operational Dataset）加入 Thread 网络 |
| `leave()` | `THREAD_NETWORK_PRIVILEGED` | 离开当前 Thread 网络 |
| `scheduleMigration()` | `THREAD_NETWORK_PRIVILEGED` | 调度迁移到新数据集 |
| `createRandomizedDataset()` | `THREAD_NETWORK_PRIVILEGED` | 生成新的随机数据集 |
| `registerStateCallback()` | -- | 观察角色、连接和启用状态 |
| `registerOperationalDatasetCallback()` | -- | 观察数据集变化 |
| `setChannelMaxPowers()` | `THREAD_NETWORK_PRIVILEGED` | 设置每个信道的最大发射功率 |

### 35.11.4 主动操作数据集（Active Operational Dataset）

`ActiveOperationalDataset` 包含加入 Thread 网络所需的所有参数。它被序列化为 TLV（类型-长度-值）字节数组，遵循 Thread 规范：

```java
// Source: packages/modules/Connectivity/thread/framework/java/android/net/thread/ActiveOperationalDataset.java
public final class ActiveOperationalDataset implements Parcelable {
    public static final int LENGTH_MAX_DATASET_TLVS = 254;
    public static final int LENGTH_EXTENDED_PAN_ID = 8;
    public static final int LENGTH_NETWORK_KEY = 16;
    public static final int LENGTH_MESH_LOCAL_PREFIX_BITS = 64;
    public static final int LENGTH_PSKC = 16;
    public static final int CHANNEL_PAGE_24_GHZ = 0;
}
```

数据集包含：

| 字段 | 长度 | 描述 |
|-------|--------|-------------|
| 网络名称（Network Name） | 1-16 字节（UTF-8） | 人类可读的网络标识符 |
| 网络密钥（Network Key） | 16 字节 | 用于网状网络的 AES-128 加密密钥 |
| 扩展 PAN ID（Extended PAN ID） | 8 字节 | 唯一的网络标识符 |
| 网状本地前缀（Mesh-Local Prefix） | 64 位 | 用于网状内部地址的 IPv6 前缀 |
| PSKc | 16 字节 | 用于专员认证的预共享密钥 |
| 信道（Channel） | 2 字节 | IEEE 802.15.4 信道（页面 + 编号） |
| PAN ID | 2 字节 | 短 PAN 标识符 |
| 安全策略（Security Policy） | 可变 | 密钥轮换时间和安全标志 |

### 35.11.5 ThreadNetworkControllerService

服务实现在 `ThreadNetworkControllerService` 中，它通过 AIDL 与本机 `ot-daemon` 进程通信：

```java
// Source: packages/modules/Connectivity/thread/service/java/com/android/server/thread/ThreadNetworkControllerService.java
final class ThreadNetworkControllerService extends IThreadNetworkController.Stub {
    // ot-daemon communication
    @Nullable private IOtDaemon mOtDaemon;
    // Network integration
    @Nullable private NetworkAgent mNetworkAgent;
    // Infrastructure link monitoring
    private Network mUpstreamNetwork;
    // TUN interface for Thread traffic
    private final TunInterfaceController mTunIfController;
    // mDNS/SRP publisher
    private final NsdPublisher mNsdPublisher;
}
```

该服务使用设备配置初始化 `ot-daemon`：

```java
// Source: ThreadNetworkControllerService.java (simplified)
private IOtDaemon getOtDaemon() throws RemoteException {
    IOtDaemon otDaemon = mOtDaemonSupplier.get();  // waits for ot_daemon
    otDaemon.initialize(
            shouldEnableThread(),
            newOtDaemonConfig(mPersistentSettings.getConfiguration()),
            mTunIfController.getTunFd(),
            mNsdPublisher,
            getMeshcopTxtAttributes(mResources.get(), mSystemProperties),
            mCountryCodeSupplier.get(),
            FeatureFlags.isTrelEnabled(),
            mOtDaemonCallbackProxy);
    otDaemon.asBinder().linkToDeath(
            () -> mHandler.post(this::onOtDaemonDied), 0);
    return otDaemon;
}
```

### 35.11.6 OpenThread 和 ot-daemon

本机 Thread 协议实现基于 [OpenThread](https://openthread.io/)，这是谷歌的开源 Thread 协议栈。`ot-daemon` 进程作为系统守护进程运行，通过 `.rc` 文件初始化：

```
# packages/modules/Connectivity/thread/apex/ot-daemon.34rc
service ot-daemon /apex/com.android.tethering/bin/ot-daemon
```

`ot-daemon` 管理：

- IEEE 802.15.4 无线电驱动程序（通过 Thread 无线电协处理器接口）
- Thread 网状协议栈（MLE、路由、6LoWPAN）
- 用于在 Thread 网状网络与 Android 网络协议栈之间传输 IPv6 流量的 TUN 接口（`thread-wpan0`）
- 用于 mDNS 服务发现的服务注册协议（SRP）

### 35.11.7 连接集成

Thread 网络通过具有 `TRANSPORT_THREAD` 的 `NetworkAgent` 与 `ConnectivityService` 集成。该服务为 Thread 接口创建 `LocalNetworkConfig` 并注册多播路由规则：

```mermaid
sequenceDiagram
    participant TNCS as ThreadNetworkControllerService
    participant OTD as ot-daemon
    participant TUN as thread-wpan0 TUN
    participant NA as NetworkAgent
    participant CS as ConnectivityService
    participant UP as Upstream Network (Wi-Fi)

    OTD->>TNCS: onThreadDeviceRoleChanged(LEADER)
    TNCS->>NA: register(TRANSPORT_THREAD)
    NA->>CS: connected
    TNCS->>CS: requestUpstreamNetwork(Wi-Fi/Ethernet)
    CS-->>TNCS: upstream network available
    TNCS->>TNCS: configure multicast routing
    Note over TUN,UP: IPv6 traffic bridged<br/>between Thread mesh and upstream
```

上游网络请求优先选择具有 INTERNET 能力的 Wi-Fi 或以太网：

```java
// Source: ThreadNetworkControllerService.java
private NetworkRequest newUpstreamNetworkRequest() {
    return new NetworkRequest.Builder()
            .addTransportType(NetworkCapabilities.TRANSPORT_WIFI)
            .addTransportType(NetworkCapabilities.TRANSPORT_ETHERNET)
            .addCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)
            .build();
}
```

### 35.11.8 临时密钥调配（Ephemeral Key Commissioning）

Thread 1.3 引入了临时密钥（ePSKc）机制用于安全设备调配。新设备可以使用短有效期密钥加入网络：

```java
// Source: ThreadNetworkController.java
// Ephemeral key states
public static final int EPHEMERAL_KEY_DISABLED = 0;
public static final int EPHEMERAL_KEY_ENABLED = 1;
public static final int EPHEMERAL_KEY_IN_USE = 2;

// Maximum lifetime of 10 minutes
private static final Duration EPHEMERAL_KEY_LIFETIME_MAX =
        Duration.ofMinutes(10);
```

启用后，外部调配器（例如智能手机应用）可以使用临时密钥与边界路由器建立 DTLS 会话，获取网络凭据，然后加入 Thread 网状网络。

### 35.11.9 国家代码和信道管理

`ThreadNetworkCountryCode` 与 Wi-Fi 和电话国家代码模块协调以确定工作区域，这会影响允许的信道和发射功率。该服务在两个模块都就绪后初始化：

```java
// Source: ThreadNetworkService.java
public void onBootPhase(int phase) {
    if (phase == SystemService.PHASE_SYSTEM_SERVICES_READY) {
        mControllerService = ThreadNetworkControllerService.newInstance(
                mContext, mPersistentSettings,
                () -> mCountryCode.getCountryCode());
        mCountryCode = ThreadNetworkCountryCode.newInstance(
                mContext, mControllerService, mPersistentSettings);
    } else if (phase == SystemService.PHASE_BOOT_COMPLETED) {
        // Delayed to BOOT_COMPLETED because Wi-Fi/Telephony
        // country code modules need to be ready first
        mCountryCode.initialize();
    }
}
```

### 35.11.10 关键源文件

| 类 | 路径 |
|-------|------|
| ThreadNetworkManager | `packages/modules/Connectivity/thread/framework/java/android/net/thread/ThreadNetworkManager.java` |
| ThreadNetworkController | `packages/modules/Connectivity/thread/framework/java/android/net/thread/ThreadNetworkController.java` |
| ActiveOperationalDataset | `packages/modules/Connectivity/thread/framework/java/android/net/thread/ActiveOperationalDataset.java` |
| ThreadNetworkService | `packages/modules/Connectivity/thread/service/java/com/android/server/thread/ThreadNetworkService.java` |
| ThreadNetworkControllerService | `packages/modules/Connectivity/thread/service/java/com/android/server/thread/ThreadNetworkControllerService.java` |
| ThreadNetworkCountryCode | `packages/modules/Connectivity/thread/service/java/com/android/server/thread/ThreadNetworkCountryCode.java` |
| ThreadNetworkFactory | `packages/modules/Connectivity/thread/service/java/com/android/server/thread/ThreadNetworkFactory.java` |
| NsdPublisher | `packages/modules/Connectivity/thread/service/java/com/android/server/thread/NsdPublisher.java` |

---
## 35.12 深入探讨：ConnectivityService 内部机制

本附录章节对 ConnectivityService 最关键的内部机制进行了更深入的探讨。

### 35.12.1 网络代理注册

当传输层（Wi-Fi、蜂窝网络等）创建 NetworkAgent 并调用 `register()` 时，ConnectivityService 通过 `handleRegisterNetworkAgent()` 处理注册过程：

```java
// Source: packages/modules/Connectivity/service/src/com/android/server/ConnectivityService.java
private void handleRegisterNetworkAgent(NetworkAgentInfo nai,
        INetworkMonitor networkMonitor) {
    if (VDBG) log("Network Monitor created for " + nai);
    // Store a copy of the declared capabilities.
    nai.setDeclaredCapabilities(nai.networkCapabilities);
    // Make sure the LinkProperties and NetworkCapabilities reflect
    // what the agent info said.
    nai.getAndSetNetworkCapabilities(mixInCapabilities(nai,
            nai.getDeclaredCapabilitiesSanitized(
                mCarrierPrivilegeAuthenticator)));
    processLinkPropertiesFromAgent(nai, nai.linkProperties);

    mNetworkAgentInfos.add(nai);
    synchronized (mNetworkForNetId) {
        mNetworkForNetId.put(nai.network.getNetId(), nai);
    }

    try {
        networkMonitor.start();
    } catch (RemoteException e) {
        e.rethrowAsRuntimeException();
    }

    if (nai.isLocalNetwork()) {
        handleUpdateLocalNetworkConfig(nai,
            null /* oldConfig */, nai.localNetworkConfig);
    }
    nai.notifyRegistered(networkMonitor);
    NetworkInfo networkInfo = nai.networkInfo;
    updateNetworkInfo(nai, networkInfo);
    maybeUpdateVpnUids(nai, null, nai.networkCapabilities);
    nai.processEnqueuedMessages(mTrackerHandler::handleMessage);
}
```

注册过程：

1. **清理能力信息（Sanitize capabilities）**：验证声明的能力，并与系统级覆盖设置进行混合
2. **处理链路属性（Process link properties）**：验证路由、DNS 服务器和接口
3. **存储代理（Store the agent）**：添加到跟踪数据结构中
4. **启动 NetworkMonitor**：开始验证探测
5. **处理本地网络（Handle local networks）**：配置 Thread 等网络的转发
6. **更新网络信息（Update network info）**：如果网络已连接，触发重新匹配
7. **处理排队消息（Process enqueued messages）**：传递注册期间排队的任何消息

### 35.12.2 重新匹配算法

`rematchAllNetworksAndRequests()` 方法是网络选择的核心。每当可能影响哪个网络最满足每个请求的条件发生变化时，它都会运行。

```java
// Source: packages/modules/Connectivity/service/src/com/android/server/ConnectivityService.java
private void rematchAllNetworksAndRequests() {
    rematchNetworksAndRequests(getNrisFromGlobalRequests());
}

private void rematchNetworksAndRequests(
        @NonNull final Set<NetworkRequestInfo> networkRequests) {
    ensureRunningOnConnectivityServiceThread();
    final long start = SystemClock.elapsedRealtime();
    final NetworkReassignment changes =
        computeNetworkReassignment(networkRequests);
    final long computed = SystemClock.elapsedRealtime();
    applyNetworkReassignment(changes, start);
    final long applied = SystemClock.elapsedRealtime();
    issueNetworkNeeds();
    final long end = SystemClock.elapsedRealtime();
    if (VDBG || DDBG) {
        log(String.format(
            "Rematched networks [computed %dms] [applied %dms] [issued %d]",
            computed - start, applied - computed, end - applied));
        log(changes.debugString());
    }
}
```

重新匹配是一个三阶段过程：

**阶段 1：计算重新分配（Compute reassignment - `computeNetworkReassignment`）**

- 对于每个网络请求，找到满足该请求的最佳网络
- 比较能力、评分和其他属性
- 构建描述所有更改的 `NetworkReassignment` 对象

**阶段 2：应用重新分配（Apply reassignment - `applyNetworkReassignment`）**

- 如果默认网络发生变化，则更新默认网络
- 向应用程序发送回调（onAvailable、onLost 等）
- 配置本地网络的转发规则
- 更新延迟销毁定时器（linger timers）

**阶段 3：发出网络需求（Issue network needs - `issueNetworkNeeds`）**

- 通知网络工厂有关未满足的请求
- 允许工厂在需要时启动新网络

### 35.12.3 NetworkReassignment 数据结构

`NetworkReassignment` 类将所有来自重新匹配的更改累积到一个原子操作中：

```java
// Source: packages/modules/Connectivity/service/src/com/android/server/ConnectivityService.java
private static class NetworkReassignment {
    static class RequestReassignment {
        @NonNull public final NetworkRequestInfo mNetworkRequestInfo;
        @Nullable public final NetworkRequest mOldNetworkRequest;
        @Nullable public final NetworkRequest mNewNetworkRequest;
        @Nullable public final NetworkAgentInfo mOldNetwork;
        @Nullable public final NetworkAgentInfo mNewNetwork;
        // ...

        public String toString() {
            final NetworkRequest requestToShow = null != mNewNetworkRequest
                    ? mNewNetworkRequest
                    : mNetworkRequestInfo.mRequests.get(0);
            return requestToShow.requestId + " : "
                    + (null != mOldNetwork
                        ? mOldNetwork.network.getNetId() : "null")
                    + " -> "
                    + (null != mNewNetwork
                        ? mNewNetwork.network.getNetId() : "null");
        }
    }

    @NonNull private final ArrayList<RequestReassignment>
        mReassignments = new ArrayList<>();
    // ...
}
```

### 35.12.4 默认网络选择

当默认网络发生变化时，ConnectivityService 必须更新内核的默认路由并通知所有感兴趣的应用程序：

```java
// Source: packages/modules/Connectivity/service/src/com/android/server/ConnectivityService.java
private void makeDefaultNetwork(
        @Nullable final NetworkAgentInfo newDefaultNetwork) {
    try {
        if (null != newDefaultNetwork) {
            mNetd.networkSetDefault(
                newDefaultNetwork.network.getNetId());
        } else {
            mNetd.networkClearDefault();
        }
    } catch (RemoteException | ServiceSpecificException e) {
        loge("Exception setting default network :" + e);
    }
}
```

完整的默认网络更改过程：

```mermaid
sequenceDiagram
    participant CS as ConnectivityService
    participant NETD as netd
    participant DNSR as DnsResolver
    participant APPS as Applications
    participant KERNEL as Kernel

    CS->>CS: rematchAllNetworksAndRequests()
    Note over CS: New best network found
    CS->>NETD: networkSetDefault(newNetId)
    NETD->>KERNEL: Update default routing rules
    CS->>DNSR: setDefaultNetwork(newNetId)
    DNSR->>DNSR: Switch DNS cache to new network
    CS->>APPS: onAvailable(newNetwork)
    CS->>APPS: onLosing(oldNetwork, lingerMs)
    Note over CS: After linger timeout
    CS->>APPS: onLost(oldNetwork)
    CS->>CS: teardownUnneededNetwork(oldNai)
```

### 35.12.5 ConnectivityFlags：特性开关

ConnectivityService 使用运行时特性开关来启用或禁用特定行为，从而实现逐步发布和快速回滚：

```java
// Source: packages/modules/Connectivity/service/src/com/android/server/connectivity/ConnectivityFlags.java
public final class ConnectivityFlags {
    // Boot namespace for this module
    public static final String NAMESPACE_TETHERING_BOOT = "tethering_boot";

    // Feature flags
    public static final String REQUEST_RESTRICTED_WIFI =
            "request_restricted_wifi";
    public static final String INGRESS_TO_VPN_ADDRESS_FILTERING =
            "ingress_to_vpn_address_filtering";
    public static final String BACKGROUND_FIREWALL_CHAIN =
            "background_firewall_chain";
    public static final String CELLULAR_DATA_INACTIVITY_TIMEOUT =
            "cellular_data_inactivity_timeout";
    public static final String WIFI_DATA_INACTIVITY_TIMEOUT =
            "wifi_data_inactivity_timeout";
    public static final String DELAY_DESTROY_SOCKETS =
            "delay_destroy_sockets";
    public static final String QUEUE_CALLBACKS_FOR_FROZEN_APPS =
            "queue_callbacks_for_frozen_apps";
    public static final String CLOSE_QUIC_CONNECTION =
            "close_quic_connection";
    public static final String CONSTRAINED_DATA_SATELLITE_METRICS =
            "constrained_data_satellite_metrics";
    public static final String USE_SATELLITE_REPORTED_SUSPENDED_AND_ROAMING =
            "use_satellite_reported_suspended_and_roaming";
    // ...
}
```

值得注意的特性开关：

| 开关 | 用途 |
|------|---------|
| `QUEUE_CALLBACKS_FOR_FROZEN_APPS` | 为冻结应用排队网络回调 |
| `DELAY_DESTROY_SOCKETS` | 网络切换时延迟销毁套接字 |
| `CLOSE_QUIC_CONNECTION` | 网络变更时关闭 QUIC 连接 |
| `BACKGROUND_FIREWALL_CHAIN` | 后台防火墙链强制执行 |
| `CELLULAR_DATA_INACTIVITY_TIMEOUT` | 蜂窝空闲超时 |
| `WIFI_DATA_INACTIVITY_TIMEOUT` | Wi-Fi 空闲超时 |
| `INGRESS_TO_VPN_ADDRESS_FILTERING` | 过滤 VPN 地址的入站流量 |
| `REQUEST_RESTRICTED_WIFI` | 允许受限 Wi-Fi 请求 |

### 35.12.6 DNS 解析器非请求事件

ConnectivityService 注册接收来自 DNS 解析器的非请求事件，以监控 DNS 健康状态并处理 NAT64 前缀变化：

```java
// Source: packages/modules/Connectivity/service/src/com/android/server/ConnectivityService.java
// DnsResolverUnsolicitedEventCallback handles:
//   onDnsHealthEvent - DNS query success/failure rates
//   onNat64PrefixEvent - NAT64 prefix discovery/removal
//   onPrivateDnsValidationEvent - Private DNS server validation
```

```java
@Override
public void onDnsHealthEvent(final DnsHealthEventParcel event) {
    NetworkAgentInfo nai = getNetworkAgentInfoForNetId(event.netId);
    if (nai != null && nai.satisfies(
            mDefaultRequest.mRequests.get(0))) {
        nai.networkMonitor().notifyDnsResponse(event.healthResult);
    }
}

@Override
public void onNat64PrefixEvent(final Nat64PrefixEventParcel event) {
    mHandler.post(() -> handleNat64PrefixEvent(
        event.netId, event.prefixOperation,
        event.prefixAddress, event.prefixLength));
}
```

### 35.12.7 阻塞原因

ConnectivityService 会跟踪特定 UID 的网络访问可能被阻塞的原因，使用位掩码表示原因：

```java
// From ConnectivityManager:
import static android.net.ConnectivityManager.BLOCKED_REASON_APP_BACKGROUND;
import static android.net.ConnectivityManager.BLOCKED_REASON_LOCKDOWN_VPN;
import static android.net.ConnectivityManager.BLOCKED_REASON_NETWORK_RESTRICTED;
import static android.net.ConnectivityManager.BLOCKED_REASON_NONE;
import static android.net.ConnectivityManager.BLOCKED_METERED_REASON_MASK;
```

阻塞原因及其触发条件：

| 原因 | 触发条件 |
|--------|---------|
| `BLOCKED_REASON_NONE` | 流量未被阻塞 |
| `BLOCKED_REASON_APP_BACKGROUND` | 应用处于后台且受到限制 |
| `BLOCKED_REASON_LOCKDOWN_VPN` | VPN 锁定模式激活，应用不在 VPN 中 |
| `BLOCKED_REASON_NETWORK_RESTRICTED` | 网络受限 |
| `BLOCKED_METERED_REASON_*` | 计量网络限制（数据节省模式） |

应用程序通过 `onBlockedStatusChanged` 回调接收阻塞状态变化。

---
## 35.13 深入探讨：Wi-Fi 内部机制

### 35.13.1 ActiveModeWarden：Wi-Fi 模式管理

`ActiveModeWarden` 管理 Wi-Fi 芯片的运行模式。现代 Wi-Fi 芯片支持多种模式的同时运行（STA + STA、STA + AP、STA + P2P 等），而该监管者负责协调这些模式。

```mermaid
graph TD
    WARDEN["ActiveModeWarden"]
    CMM1["ConcreteClientModeManager<br/>(Primary STA)"]
    CMM2["ConcreteClientModeManager<br/>(Secondary STA)"]
    SAM["SoftApManager<br/>(AP Mode)"]
    CMI1["ClientModeImpl<br/>(wlan0)"]
    CMI2["ClientModeImpl<br/>(wlan1)"]

    WARDEN --> CMM1
    WARDEN --> CMM2
    WARDEN --> SAM
    CMM1 --> CMI1
    CMM2 --> CMI2
```

### 35.13.2 客户端角色

每个 `ClientModeManager` 在特定角色下运行：

```java
// Source: packages/modules/Wifi/service/java/com/android/server/wifi/ClientModeImpl.java
// ROLE_CLIENT_PRIMARY - the main STA interface (handles default connection)
// ROLE_CLIENT_LOCAL_ONLY - local-only connection (P2P, local hotspot)
// ROLE_CLIENT_SECONDARY_LONG_LIVED - persistent secondary (dual-STA)
// ROLE_CLIENT_SECONDARY_TRANSIENT - temporary secondary (make-before-break)
// ROLE_CLIENT_SCAN_ONLY - scan-only mode (no connection)
```

双 STA 架构可实现：

- **先接后断**（MBB）：在断开旧网络之前先连接到新网络，消除切换期间的连接中断
- **双同时连接**：同时连接到两个不同的网络（例如，互联网 + 物联网网络）
- **连接时的 Wi-Fi Direct**：在 P2P 期间保持 STA 连接

### 35.13.3 Wi-Fi 扫描架构

Wi-Fi 扫描是一个多层过程：

```mermaid
graph TD
    subgraph "Scan Requestors"
        APP_SCAN["App Scan Request"]
        AUTO_SCAN["Auto-join Scan"]
        CONN_SCAN["Connectivity Scan"]
        PNO["Preferred Network Offload"]
    end

    subgraph "Scan Coordination"
        PROXY["ScanRequestProxy"]
        SCHED["WifiScanningScheduler"]
    end

    subgraph "Execution"
        SCANNER["WifiScanner"]
        WNATIVE["WifiNative"]
        DRIVER["Wi-Fi Driver"]
    end

    APP_SCAN --> PROXY
    AUTO_SCAN --> SCHED
    CONN_SCAN --> SCHED
    PNO --> WNATIVE
    PROXY --> SCANNER
    SCHED --> SCANNER
    SCANNER --> WNATIVE
    WNATIVE --> DRIVER
```

**首选网络卸载（PNO）**：即使在 CPU 休眠时也能运行的硬件卸载扫描。Wi-Fi 固件扫描首选网络，仅在找到匹配项时唤醒 CPU。

### 35.13.4 Wi-Fi 安全协议

`ClientModeImpl` 支持全面的安全协议集：

| 协议 | 密钥 | 认证 | 引入版本 |
|----------|-----|---------------|------------|
| Open | 无 | 无 | 原始 |
| WEP | 共享密钥 | 预共享密钥 | 原始（已弃用） |
| WPA-Personal | TKIP/AES | PSK | Android 1.0 |
| WPA2-Personal | AES | PSK | Android 1.0 |
| WPA3-Personal | AES | SAE | Android 10 |
| WPA2-Enterprise | AES | 802.1X/EAP | Android 1.0 |
| WPA3-Enterprise | AES-256 | 802.1X/EAP | Android 10 |
| OWE | AES | 机会性 | Android 10 |
| WAPI | SMS4 | 证书/PSK | Android 11 |
| DPP | AES | 设备配置 | Android 10 |

### 35.13.5 Wi-Fi 网络评分细节

`WifiNetworkSelector` 使用复杂的评分算法：

```mermaid
graph TD
    SCAN["Scan Results"]
    FILTER["Filter:<br/>- Security compatible<br/>- BSSID not blocked<br/>- Signal above threshold"]
    SCORE["Score each candidate:<br/>+ RSSI score (band-weighted)<br/>+ Security bonus<br/>+ Saved network bonus<br/>+ Suggestion bonus<br/>+ Current network bonus<br/>- Penalty for recent failures"]
    SELECT["Select highest score"]
    CONNECT["Initiate connection"]

    SCAN --> FILTER
    FILTER --> SCORE
    SCORE --> SELECT
    SELECT --> CONNECT
```

---
## 35.14 深入剖析：netd 内部机制

### 35.14.1 netd 进程架构

`netd` 进程以 `root`（或带有 `CAP_NET_ADMIN` 权限）运行，由多个线程组成：

```mermaid
graph TD
    subgraph "netd Process"
        MAIN["Main Thread<br/>(Binder server)"]
        NNS["NetdNativeService<br/>(AIDL Binder)"]
        NHW["NetdHwService<br/>(HIDL/AIDL HAL)"]
        FWS["FwmarkServer<br/>(UNIX socket)"]
        NLH["NetlinkHandler<br/>(Netlink listener)"]
        DNS["DnsResolver<br/>(shared library)"]
    end

    subgraph "Clients"
        CS_C["ConnectivityService"]
        BIONIC_C["Bionic libc"]
        KERNEL_C["Kernel Events"]
    end

    CS_C -->|"Binder"| NNS
    BIONIC_C -->|"UNIX socket"| FWS
    KERNEL_C -->|"Netlink"| NLH
    NNS --> NHW
```

### 35.14.2 IptablesRestoreController

`netd` 并非执行单独的 iptables 命令（每次规则变更都需要 fork 一个进程），而是使用 `iptables-restore` 批量提交规则更新：

```cpp
// Source: system/netd/server/IptablesRestoreController.cpp
// The controller maintains persistent stdin/stdout pipes to iptables-restore
// processes, sending batches of rules and reading back results.
```

这种方式提供了：

- **原子性（Atomicity）**：多条规则作为一个事务一次性应用
- **性能（Performance）**：无需为每条规则付出进程 fork 开销
- **错误处理（Error handling）**：批量中的失败会整体报告

### 35.14.3 SockDiag：套接字诊断

`SockDiag` 类利用 Linux 的 SOCK_DIAG netlink 接口来枚举和操作内核套接字：

**源文件：** `system/netd/server/SockDiag.cpp`

其用途包括：

- **销毁套接字（Socket destruction）**：当 VPN 启用/禁用或网络发生变化时，需要销毁现有套接字，强制应用程序通过新路径重新连接
- **连接跟踪（Connection tracking）**：枚举 TCP 连接以进行诊断
- **基于 UID 的套接字操作（UID-based socket operations）**：按应用程序 UID 定位套接字

### 35.14.4 WakeupController

`WakeupController` 跟踪哪些网络数据包将设备从休眠状态唤醒：

**源文件：** `system/netd/server/WakeupController.cpp`

它使用 NFLOG（Netfilter 日志记录）在设备唤醒时捕获数据包元数据，帮助识别导致过度唤醒的应用程序。

### 35.14.5 TcpSocketMonitor

`TcpSocketMonitor` 以固定间隔轮询 TCP 套接字统计信息，以检测网络质量问题：

**源文件：** `system/netd/server/TcpSocketMonitor.cpp`

监控的指标包括：

- 重传计数（Retransmission count）
- 往返时间（Round-trip time, RTT）
- 发送拥塞窗口大小（Send congestion window size）
- 丢包率（Packet loss rate）

---
## 35.15 深入剖析：NetworkMonitor 验证机制

### 35.15.1 探测配置

NetworkMonitor 的探测行为可通过 DeviceConfig 和资源叠加层进行高度配置：

```java
// Source: packages/modules/NetworkStack/src/com/android/server/connectivity/NetworkMonitor.java
// Configurable probe URLs
// CAPTIVE_PORTAL_HTTPS_URL - HTTPS validation URL
// CAPTIVE_PORTAL_HTTP_URL - HTTP captive portal probe URL
// CAPTIVE_PORTAL_FALLBACK_URL - Fallback probe URL
// CAPTIVE_PORTAL_OTHER_FALLBACK_URLS - Additional fallback URLs
// CAPTIVE_PORTAL_OTHER_HTTPS_URLS - Additional HTTPS URLs
// CAPTIVE_PORTAL_OTHER_HTTP_URLS - Additional HTTP URLs
```

| 配置项 | 默认值 | 作用 |
|--------------|---------|---------|
| HTTP 探测 URL | `connectivitycheck.gstatic.com/generate_204` | 主要门户检测 |
| HTTPS 探测 URL | `www.google.com/generate_204` | TLS 验证 |
| 探测超时时间 | 10 秒 | 每次探测的最长等待时间 |
| DNS 超时时间 | 5 秒 | DNS 解析超时时间 |
| 评估间隔 | 可变 | 验证尝试之间的时间间隔 |
| 数据停滞 DNS 阈值 | 连续 5 次 | DNS 超时阈值 |
| 数据停滞 TCP 间隔 | 2 秒 | TCP 指标轮询间隔 |

### 35.15.2 多 URL 探测

为减少误报，NetworkMonitor 支持同时探测多个 URL：

```mermaid
graph TD
    START["Start Validation"]
    HTTP["HTTP Probe<br/>(generate_204)"]
    HTTPS["HTTPS Probe<br/>(google.com)"]
    FB1["Fallback Probe 1"]
    FB2["Fallback Probe 2"]

    START --> HTTP
    START --> HTTPS

    HTTP -->|"204"| PASS_H["HTTP Pass"]
    HTTP -->|"302"| PORTAL["Captive Portal"]
    HTTP -->|"timeout"| FB1
    HTTP -->|"200 with content"| PORTAL

    HTTPS -->|"204"| PASS_S["HTTPS Pass"]
    HTTPS -->|"TLS error"| PARTIAL["Partial Connectivity"]

    FB1 -->|"204"| PASS_F["Fallback Pass"]
    FB1 -->|"fail"| FB2

    PASS_H --> COMBINE["Combine Results"]
    PASS_S --> COMBINE
    PASS_F --> COMBINE
    PORTAL --> RESULT["Final Result"]
    PARTIAL --> RESULT
    COMBINE --> RESULT
```

### 35.15.3 私有 DNS 验证

当配置了私有 DNS（DoT/DoH）时，NetworkMonitor 会执行额外的验证：

```java
// Source: NetworkMonitor.java
// Private DNS validation probes the configured DoT/DoH server with a
// synthetic DNS query to verify it is reachable and functioning.
// The probe hostname has the format:
//   <random>-dnsotls-ds.metric.gstatic.com
// This ensures the probe goes through the actual DNS resolution path.
```

验证过程如下：

1. 解析私有 DNS 主机名以获取服务器 IP
2. 与端口 853（DoT）建立 TLS 连接，或通过 HTTPS（DoH）建立连接
3. 发送一个合成的 DNS 查询
4. 验证响应是否有效
5. 若成功，则将私有 DNS 标记为已验证
6. 若失败，则标记为损坏，并可选择回退到明文 DNS

### 35.15.4 强制门户用户流程

当检测到强制门户时，系统会引导用户完成登录：

```mermaid
sequenceDiagram
    participant NM as NetworkMonitor
    participant CS as ConnectivityService
    participant NM_SVC as NotificationManager
    participant USER as User
    participant CPA as CaptivePortalLogin Activity
    participant PORTAL as Captive Portal

    NM->>CS: reportCaptivePortal(redirectUrl)
    CS->>NM_SVC: Show "Sign in to network" notification
    USER->>NM_SVC: Tap notification
    NM_SVC->>CPA: Launch CaptivePortalLogin
    CPA->>PORTAL: Load sign-in page in WebView
    USER->>PORTAL: Complete sign-in
    PORTAL->>CPA: Redirect to success
    CPA->>NM: APP_RETURN_DISMISSED
    NM->>NM: Re-validate network
    NM->>CS: reportNetworkConnectivity(true)
    CS->>CS: Update capabilities (VALIDATED)
```

---
## 35.16 深入探讨：IPv6 专有网络与 CLAT

### 35.16.1 NAT64 / CLAT 架构

Android 通过结合 DNS64（合成 AAAA 记录）和 CLAT（客户端侧本地地址转换，Client-side Local Address Translation）支持 IPv6 专有网络（IPv6-only networks）。CLAT 在连接模块中运行，将 IPv4 数据包转换为 IPv6，以便在 IPv6 专有网络上传输。

**源目录：** `packages/modules/Connectivity/clatd/`

```mermaid
graph LR
    subgraph "Application"
        APP["IPv4 App<br/>(connects to 203.0.113.1)"]
    end

    subgraph "CLAT (clatd)"
        CLAT_IN["clat4 interface<br/>(192.0.0.4)"]
        XLAT["IPv4 -> IPv6<br/>Translation"]
    end

    subgraph "Network"
        V6_NET["IPv6-only Network"]
        NAT64["NAT64 Gateway<br/>(ISP)"]
        V4_DST["IPv4 Destination<br/>(203.0.113.1)"]
    end

    APP -->|"IPv4 packet<br/>dst: 203.0.113.1"| CLAT_IN
    CLAT_IN --> XLAT
    XLAT -->|"IPv6 packet<br/>dst: 64:ff9b::203.0.113.1"| V6_NET
    V6_NET --> NAT64
    NAT64 -->|"IPv4 packet<br/>dst: 203.0.113.1"| V4_DST
```

CLAT 提供：

- 在 IPv6 专有网络上的透明 IPv4 连接
- 每进程 CLAT 接口（v4-wlan0、v4-rmnet0）
- 基于 BPF 加速的翻译（BPF-accelerated translation）以提升性能
- 通过 DNS64 前缀发现（DNS64 prefix discovery）实现自动配置

### 35.16.2 DNS64 前缀发现

DnsResolver 通过查询 `ipv4only.arpa` 的合成 AAAA 记录来发现 NAT64 前缀：

```mermaid
sequenceDiagram
    participant DR as DnsResolver
    participant DNS as DNS Server
    participant CS as ConnectivityService

    DR->>DNS: AAAA query for ipv4only.arpa
    DNS-->>DR: AAAA: 64:ff9b::192.0.0.170
    DR->>DR: Extract prefix: 64:ff9b::/96
    DR->>CS: onNat64PrefixEvent(prefix)
    CS->>CS: Start CLAT on interface
```

---
## 35.17 深入探讨：网络共享卸载（Tethering Offload）

### 35.17.1 硬件卸载 HAL（Hardware Offload HAL）

除了基于 BPF 的卸载外，Android 还通过 HAL 接口支持硬件网络共享卸载：

**源文件：**
`packages/modules/Connectivity/Tethering/src/com/android/networkstack/tethering/OffloadHalAidlImpl.java`

硬件卸载 HAL 允许调制解调器或网络处理器完全在硬件中处理网络共享转发，实现零 CPU 参与下的最大吞吐量。

```mermaid
graph TD
    subgraph "Software Path"
        PKT_SW["Packet"] --> KERNEL_SW["Kernel IP Stack"]
        KERNEL_SW --> IPTABLES_SW["iptables NAT"]
        IPTABLES_SW --> OUT_SW["Output"]
    end

    subgraph "BPF Path"
        PKT_BPF["Packet"] --> BPF_P["BPF Program"]
        BPF_P --> OUT_BPF["Output"]
    end

    subgraph "Hardware Path"
        PKT_HW["Packet"] --> HW_ENGINE["HW Offload Engine"]
        HW_ENGINE --> OUT_HW["Output"]
    end

    style PKT_SW fill:#ffcdd2
    style PKT_BPF fill:#fff9c4
    style PKT_HW fill:#c8e6c9
```

性能对比：

- **软件路径**：约 500 Mbps（受 CPU 限制）
- **BPF 路径**：约 2 Gbps（内核旁路）
- **硬件路径**：线路速率（零 CPU）

### 35.17.2 连接跟踪集成（Connection Tracking Integration）

`BpfCoordinator` 与 Linux 连接跟踪子系统（conntrack）集成，用于监控活动的 NAT 会话：

```java
// Source: packages/modules/Connectivity/Tethering/src/com/android/networkstack/tethering/BpfCoordinator.java
import static com.android.net.module.util.ip.ConntrackMonitor.ConntrackEvent;
```

连接跟踪事件会触发 BPF 映射更新：

- **新连接**：在 BPF 映射中安装转发条目
- **连接更新**：刷新超时时间，更新计数器
- **连接销毁**：从 BPF 映射中移除条目

---
## 35.18 深入探讨：QUIC 与现代协议

### 35.18.1 QUIC 连接管理

ConnectivityService 在「网络（Network）」切换期间包含对 QUIC (HTTP/3) 连接的处理：

```java
// Source: ConnectivityFlags.java
public static final String CLOSE_QUIC_CONNECTION =
        "close_quic_connection";
```

与 TCP 不同，QUIC 连接使用 UDP，并且在网络变更时可能无法被正确重置。`CLOSE_QUIC_CONNECTION` 标志允许显式终止 QUIC 连接，以防止出现失效连接。

### 35.18.2 网络变更时的套接字销毁

当默认网络发生变更时，ConnectivityService 可以销毁旧网络上的套接字，强制应用重新连接：

```java
// Source: ConnectivityFlags.java
public static final String DELAY_DESTROY_SOCKETS =
        "delay_destroy_sockets";
```

套接字销毁过程：

1. 识别绑定到旧网络的套接字（通过 UID 范围和 fwmark）
2. 使用 `SockDiag` 接口为 TCP 套接字发送 RST
3. 对于 QUIC，如果启用了该标志，则发送 CONNECTION_CLOSE
4. （可选）延迟销毁以允许平滑迁移

---
## 35.19 深入探讨：卫星连接（Satellite Connectivity）

### 35.19.1 卫星网络支持（Satellite Network Support）

Android 包含对基于卫星的连接的支持，该功能为应急和远程场景而添加：

```java
// Source: ConnectivityService.java imports
import static android.net.NetworkCapabilities.TRANSPORT_SATELLITE;

// Source: ConnectivityFlags.java
public static final String CONSTRAINED_DATA_SATELLITE_METRICS =
        "constrained_data_satellite_metrics";
public static final String USE_SATELLITE_REPORTED_SUSPENDED_AND_ROAMING =
        "use_satellite_reported_suspended_and_roaming";
```

卫星网络被视为一种具有特殊特性的独立传输类型：

- **高延迟（High latency）**：往返时间（round-trip times）为 500ms 以上（GEO）至 20-50ms（LEO）
- **带宽受限（Bandwidth constrained）**：吞吐量（throughput）有限
- **间歇性（Intermittent）**：在卫星切换（hand-off）期间可能暂停
- **计量计费（Metered）**：通常按字节计费

ConnectivityService 使用运营商上报的状态（carrier-reported status），以不同于地面网络的方式处理卫星特定的状态，如暂停（suspended）和漫游（roaming）。

---
## 35.20 深入解析：Thread 网状网络

### 35.20.1 Thread 网络支持

Android 包含对 Thread 的支持，这是一种专为 IoT 设备设计的低功耗网状网络协议：

```java
// Source: ConnectivityService.java imports
import static android.net.NetworkCapabilities.TRANSPORT_THREAD;

// Source: ConnectivityFlags.java imports
import static com.android.server.connectivity.ConnectivityFlags.SATISFIED_BY_LOCAL_NETWORK_METRICS;
```

Thread 网络被归类为本地网络（`NET_CAPABILITY_LOCAL_NETWORK`），并通过 Thread Network 模块进行管理：

```
// Source: packages/modules/Connectivity/thread/
```

Thread 的集成支持以下功能：

- 边界路由器功能（Thread <-> Wi-Fi/Ethernet）
- 支持智能家居设备的 Matter 协议
- 基于 6LoWPAN 的 IPv6 网状网络
- 为电池供电设备提供低功耗运行

---
## 35.21 深入探讨：网络权限模型（Network Permissions Model）

### 35.21.1 权限层次结构（Permission Hierarchy）

Android 的网络访问由多层权限模型（multi-layered permission model）管控：

```mermaid
graph TD
    subgraph "Application Permissions"
        INTERNET["android.permission.INTERNET<br/>(normal permission, auto-granted)"]
        NET_STATE["ACCESS_NETWORK_STATE<br/>(normal permission)"]
        WIFI_STATE["ACCESS_WIFI_STATE<br/>(normal permission)"]
        CHANGE_NET["CHANGE_NETWORK_STATE<br/>(normal permission)"]
        CHANGE_WIFI["CHANGE_WIFI_STATE<br/>(normal permission)"]
        FINE_LOC["ACCESS_FINE_LOCATION<br/>(dangerous permission)"]
    end

    subgraph "System Permissions"
        NET_ADMIN["NETWORK_SETTINGS<br/>(signature/privileged)"]
        NET_STACK["NETWORK_STACK<br/>(signature/privileged)"]
        MAINLINE["MAINLINE_NETWORK_STACK<br/>(module permission)"]
        CONN_INTERNAL["CONNECTIVITY_INTERNAL<br/>(signature)"]
    end

    INTERNET --> |"Required for"| SOCKET["Socket creation"]
    NET_STATE --> |"Required for"| QUERY["Query network state"]
    FINE_LOC --> |"Required for"| SCAN["Wi-Fi scan results"]
    NET_ADMIN --> |"Required for"| CONFIG["Network configuration"]
    NET_STACK --> |"Required for"| STACK["NetworkStack operations"]
```

### 35.21.2 INTERNET 权限（INTERNET Permission）的强制执行

`INTERNET` 权限在 Android 中具有独特性：它在内核层面通过 `inet` 补充组（supplementary group，GID 3003）强制执行。当应用拥有该权限时，其进程在 fork 时会被赋予该组。内核对网络安全的强化检查（通过 `/proc/sys/net/` 配置）限制只有具备相应 GID 的进程才能创建套接字（socket）。

```
// From system/netd/server/NetdNativeService.h
binder::Status trafficSetNetPermForUids(
    int32_t permission,
    const std::vector<int32_t>& uids) override;
```

没有 `INTERNET` 权限的应用实际上无法创建 AF_INET 或 AF_INET6 套接字——`socket()` 系统调用会返回 `EACCES`。

### 35.21.3 Wi-Fi 扫描的位置权限（Location Permission）

自 Android 8.0 起，访问 Wi-Fi 扫描结果需要位置权限（location permission），因为 BSSID/SSID 数据可用于位置追踪。ConnectivityService 和 WifiService 会根据调用者的权限级别对位置敏感数据进行擦写处理：

```java
// Source: packages/modules/Connectivity/framework/src/android/net/NetworkCapabilities.java
// Redaction levels for NetworkCapabilities
import static android.net.NetworkCapabilities.REDACT_FOR_ACCESS_FINE_LOCATION;
import static android.net.NetworkCapabilities.REDACT_FOR_LOCAL_MAC_ADDRESS;
import static android.net.NetworkCapabilities.REDACT_FOR_NETWORK_SETTINGS;
import static android.net.NetworkCapabilities.REDACT_FOR_THREAD_NETWORK_PRIVILEGED;
import static android.net.NetworkCapabilities.REDACT_NONE;
```

### 35.21.4 基于 UID 的网络隔离（UID-Based Network Isolation）

Android 中的每个套接字都会标记其所属的 UID。这实现了以下功能：

- 基于 UID 的防火墙规则（允许/拒绝网络访问）
- 基于 UID 的流量统计（数据用量追踪）
- 基于 UID 的 VPN 路由（按应用 VPN）
- 基于 UID 的网络选择（企业配置文件）

UID 信息流经以下环节：

1. 进程创建（内核分配 UID）
2. 套接字创建（内核通过 cgroup 将套接字标记为对应 UID）
3. BPF 程序（从套接字读取 UID，应用策略）
4. iptables/nftables（匹配 UID 进行过滤）

---
## 35.22 深入探究：多播与mDNS

### 35.22.1 mDNS服务发现

mDNS（多播DNS）为Android的网络服务发现（NSD）API提供支持。其实现已迁移至Connectivity模块：`NsdService`（位于 `packages/modules/Connectivity/service-t/src/com/android/server/NsdService.java`）驱动着纯Java的mDNS协议栈，该协议栈位于 `packages/modules/Connectivity/service-t/src/com/android/server/connectivity/mdns/` 目录下（包括 `MdnsDiscoveryManager`、`MdnsAdvertiser`、`MdnsSocketProvider` 以及数据包读写类）。因此，服务发现和广告不再依赖于原生守护进程。一个名为 `MDnsService` 的旧版实现仍然存在于 `system/netd/server/MDnsService.cpp` 中，作为兼容性后端，但新设备会使用模块内的Java后端。

mDNS支持以下功能：

- 本地网络上的设备发现（例如Chromecast、打印机）
- 服务广告（NSD - 网络服务发现API）
- 零配置网络

在Android 17中，NSD发现还受限于基于「应用级别、服务类型级别」的访问模型，该模型由 `ACCESS_LOCAL_NETWORK` 权限和系统「选择器」UI 管控。该访问控制流程将在第35.28节中介绍。

### 35.22.2 本地网络的多播路由

ConnectivityService管理着本地网络（如Thread网络等）的多播路由：

```java
// Source: ConnectivityService.java
import static android.net.MulticastRoutingConfig.FORWARD_NONE;
```

多播路由配置控制着多播数据包在本地网络接口与上游网络之间的转发方式，从而实现物联网设备跨网络边界的通信。
## 35.23 深入探讨：DSCP 策略

### 35.23.1 差异化服务代码点（DSCP）标记

ConnectivityService 支持用于 QoS（服务质量）标记的 DSCP 策略管理：

```java
// Source: ConnectivityService.java
import com.android.server.connectivity.DscpPolicyTracker;
```

DSCP 策略允许应用标记其流量，以便网络基础设施进行优先级处理。`DscpPolicyTracker` 通过流量控制（TC）机制管理每网络的 DSCP 规则。

```java
// NetworkAgent DSCP events
public static final int EVENT_REMOVE_ALL_DSCP_POLICIES = BASE + /* ... */;
```

---
## 35.24 深入探讨：QoS 与 Keepalive

### 35.24.1 Socket Keepalive

Android 提供了硬件卸载的 socket keepalive 功能，用于维护网络地址转换（NAT）绑定和检测连接故障：

```java
// Source: packages/modules/Connectivity/framework/src/android/net/NetworkAgent.java
// Keepalive management messages
public static final int CMD_START_SOCKET_KEEPALIVE = BASE + 11;
public static final int CMD_STOP_SOCKET_KEEPALIVE = BASE + 12;
public static final int EVENT_SOCKET_KEEPALIVE = BASE + 13;
public static final int CMD_ADD_KEEPALIVE_PACKET_FILTER = BASE + 16;
public static final int CMD_REMOVE_KEEPALIVE_PACKET_FILTER = BASE + 17;
```

硬件 keepalive 卸载流程：

1. 应用程序通过 `SocketKeepalive` 请求 keepalive
2. `ConnectivityService` 分配一个硬件槽位
3. `NetworkAgent` 配置硬件发送周期性数据包
4. 对于 TCP，还会安装数据包过滤器以处理 ACK 响应
5. CPU 保持休眠状态，仅网络硬件处于活动状态

```mermaid
sequenceDiagram
    participant App as Application
    participant CS as ConnectivityService
    participant KT as KeepaliveTracker
    participant NA as NetworkAgent
    participant HW as Wi-Fi Hardware

    App->>CS: startNattKeepalive(network, interval)
    CS->>KT: handleStartKeepalive()
    KT->>NA: CMD_START_SOCKET_KEEPALIVE(slot, interval)
    NA->>HW: Configure keepalive offload
    HW->>HW: Send keepalive packet every N seconds
    Note over HW: CPU sleeps, hardware maintains NAT binding
    HW->>NA: EVENT_SOCKET_KEEPALIVE(error)
    NA->>KT: Report status
    KT->>App: Callback with result
```

### 35.24.2 QoS 回调

`ConnectivityService` 支持针对需要监控质量指标的应用程序提供基于流的服务质量（QoS）回调：

```java
// Source: NetworkAgent.java
public static final int CMD_REGISTER_QOS_CALLBACK = BASE + 20;
```

QoS 回调提供以下信息：

- EPS 承载 QoS 属性（LTE）
- NR QoS 会话属性（5G）
- 每个流的带宽和延迟信息

---
## 35.25 网络类型及其 Android 表示

### 35.25.1 完整传输层到实现的映射

| 传输层 | 接口模式 | NetworkAgent 位置 | HAL |
|-----------|------------------|----------------------|-----|
| Wi-Fi | wlan0, wlan1 | `WifiNetworkAgent`（在 ClientModeImpl 中） | Wi-Fi AIDL HAL |
| 蜂窝网络 | rmnet0, rmnet1 | `TelephonyNetworkAgent`（在 TelephonyNetworkFactory 中） | Radio AIDL HAL |
| 以太网 | eth0 | `EthernetNetworkAgent` | 无（内核驱动） |
| 蓝牙 | bt-pan | `BluetoothNetworkAgent`（在 BluetoothPan 中） | Bluetooth AIDL HAL |
| VPN | tun0, ipsec0 | Vpn 内部代理 | 无（内核 TUN） |
| Wi-Fi Aware | aware0 | `WifiAwareNetworkAgent` | Wi-Fi AIDL HAL |
| LoWPAN | lowpan0 | `LowpanNetworkAgent` | LoWPAN HAL |
| Thread | thread0 | `ThreadNetworkAgent` | Thread HAL |
| 卫星 | sat0 | `SatelliteNetworkAgent` | Satellite HAL |
| 测试 | test0 | `TestNetworkAgent` | 无 |

### 35.25.2 网络生命周期完整流程

网络从创建到销毁的完整生命周期：

```mermaid
graph TD
    NF["NetworkFactory.register()"] -->|"Advertise capabilities"| CS1["CS: Track factory"]
    APP["App: requestNetwork()"] --> CS2["CS: File request"]
    CS2 -->|"Match factory"| NF2["Factory: CMD_REQUEST_NETWORK"]
    NF2 --> NA_CREATE["Create NetworkAgent"]
    NA_CREATE --> NA_REG["NetworkAgent.register()"]
    NA_REG --> CS3["CS: handleRegisterNetworkAgent()"]
    CS3 --> NM_START["NetworkMonitor.start()"]
    NM_START --> PROBE["Validation probes"]
    PROBE -->|"Valid"| CS4["CS: NET_CAPABILITY_VALIDATED"]
    CS4 --> REMATCH["CS: rematchAllNetworksAndRequests()"]
    REMATCH --> NOTIFY["CS: Notify apps (onAvailable)"]
    NOTIFY --> ACTIVE["Network is ACTIVE"]
    ACTIVE -->|"Score decrease or<br/>better network"| LINGER["LINGERING"]
    LINGER -->|"30s timeout"| TEARDOWN["CS: teardownUnneededNetwork()"]
    LINGER -->|"New request matches"| ACTIVE
    ACTIVE -->|"Transport disconnect"| UNREGISTER["NetworkAgent.unregister()"]
    TEARDOWN --> DESTROY["CS: destroyNativeNetwork()"]
    UNREGISTER --> DESTROY
    DESTROY --> CLEANUP["CS: Cleanup routes, DNS, fwmarks"]
    CLEANUP --> NOTIFY_LOST["CS: Notify apps (onLost)"]
    NOTIFY_LOST --> DONE["Network removed"]
```

此完整流程图展示了网络如何经历从工厂注册、活跃使用、闲置等待到最终拆除的各个阶段，突出了应用程序、ConnectivityService、NetworkAgent、NetworkMonitor 与内核之间的交互。
## 35.26 多代理与多 PAC 框架

### 35.26.1 为何需要新的代理栈

过去，Android 仅支持一个全局系统级 HTTP 代理。该代理要么是静态的主机/端口，要么是一个「代理自动配置（Proxy Auto-Config，PAC）」URL：一个 JavaScript 文件，其 `FindProxyForURL(url, host)` 函数返回针对给定请求应使用的代理（如果有）。旧实现位于 `packages/modules/Connectivity/service/src/com/android/server/connectivity/ProxyTracker.java`，它持有一个全局 `ProxyInfo`，并且对于 PAC，会将脚本交给一个单独的进程外 PAC 处理器。所有网络和所有应用共享同一个代理决策。

这种模型在多网络设备上会失效。受管的工作网络可能自带 PAC 脚本，而个人 Wi-Fi 不使用；VPN 可能需要与底层传输不同的代理。Android 17 引入了一个重新设计的代理栈，能够同时运行「多个独立的 PAC 脚本」，并根据上下文（网络、用户或应用 UID）进行选择。新版 PAC 处理器的 AIDL 头文件直接说明了目标：支持「运行多个 PacProcessor，以便根据上下文（如网络、用户或应用 UID）使用不同的 PAC 脚本」（`packages/modules/Connectivity/commercial/pac/multipacprocessor/src/com/android/multipacprocessor/IMultiPacService.aidl`）。

这是 17 代码树中一个已搭建骨架的功能：连接、服务契约和协调器已通过标志就位，而若干叶操作仍为存根（`UnsupportedOperationException`）。此处对其加以记录，因为架构是持久化的部分，也是集成开发者需要理解的内容。

### 35.26.2 两个协作服务：PacProcessor 与 ProxyServer

新栈将旧单一 PAC 服务的工作拆分为两个协作的、驻留在 APEX 中的服务，每个服务运行自己的一对 `{ProxyServer; PacProcessor}` 实例池：

- **MultiPacService** —— 运行实际评估 PAC JavaScript 的 `PacProcessor` 实例。包 `com.android.multiproxyhandler` 提供代理侧；包 `com.android.multipacprocessor` 提供 PAC 侧（`packages/modules/Connectivity/commercial/pac/multipacprocessor/src/com/android/multipacprocessor/MultiPacService.java`）。
- **MultiProxyService** —— 运行本地 HTTP 代理服务器。根据其 AIDL 文档，其目的在于「运行本地 HTTP 服务器 [...] 为无法直接访问 PacProcessor 的应用提供 PAC 支持」（`packages/modules/Connectivity/commercial/pac/multiproxyhandler/src/com/android/multiproxyhandler/MultiProxyService.java`）。

两者均通过 AIDL 存根暴露 ——
`packages/modules/Connectivity/commercial/pac/multipacprocessor/src/com/android/multipacprocessor/IMultiPacService.aidl`
和
`packages/modules/Connectivity/commercial/pac/multiproxyhandler/src/com/android/multiproxyhandler/IMultiProxyService.aidl`。
在 17 代码树中，两个接口体均为故意留空的占位符；绑定、生命周期和 Intent 契约已确定，RPC 方法将在实现落地时填充。两个应用都位于 Connectivity（`com.android.tethering`）APEX 中，这就是协调器将其服务查找限制在 `/apex/com.android.tethering/` 下的包的原因。

### 35.26.3 PacCoordinator

编排器是 `PacCoordinator`
（`packages/modules/Connectivity/service/src/com/android/server/connectivity/proxy/PacCoordinator.java`）。
其类注释描述了角色：它协调「PAC 脚本下载并管理 MultiPacService 和 MultiProxyService 服务 [...] 跟踪当前正在使用的 PAC 脚本，并确保服务于这些脚本的相应 PAC 组件正在运行」。

它完全在 ConnectivityService 处理线程上运行。每个公共方法都以 `ensureRunningOnHandlerThread()` 开头，服务绑定回调通过 `mConnectivityServiceHandler::post` 发布回该处理线程，因此所有状态变更都是单线程的。两个关键入口点是：

```java
// PacCoordinator.java
public void startServingPacScript(ProxyInfo proxy, Optional<Integer> netId) {
    ensureRunningOnHandlerThread();
    bindToPacComponentsIfNeeded();
    mPacDownloader.downloadPacScript(
            new PacKey(proxy.getPacFileUrl(), netId), this::onPacScriptDownloaded);
}

public void stopServingPacScript(ProxyInfo proxy, Optional<Integer> netId) { ... }
```

`startServingPacScript()` 在必要时绑定到两个服务，然后安排下载 PAC 脚本，完成后要求两个服务为那个脚本启动一个 `{ProxyServer; PacProcessor}` 对。如果该键已有一对在运行，则调用为空操作。键是 `PacKey`
（`packages/modules/Connectivity/commercial/pac/common/src/com/android/commercial/PacKey.java`），一个可打包的对，包含 PAC `Uri` 和一个 `Optional<Integer>` 网络 ID —— `Optional.empty()`（序列化为 `-1`）表示默认网络。下载本身委托给 `PacDownloader`
（`packages/modules/Connectivity/service/src/com/android/server/connectivity/proxy/PacDownloader.java`），它通过请求的网络获取脚本，以便按网络获取 PAC。

绑定使用 `BIND_AUTO_CREATE | BIND_NOT_FOREGROUND`。`NOT_FOREGROUND` 标志是有意为之：长时间运行或阻塞的 PAC 评估（代理服务器在解析 URL 时会阻塞调用 PAC 处理器）不得将系统进程拖拽到前台优先级状态。

描述 PAC 请求通过协调器的流程：

```mermaid
graph TD
    PT["MultiProxyTracker<br/>(IProxyTracker)"] -->|"network proxy changed"| PC["PacCoordinator<br/>(CS handler thread)"]
    PC -->|"bindToPacComponentsIfNeeded()"| BIND["bindService<br/>(BIND_AUTO_CREATE | BIND_NOT_FOREGROUND)"]
    BIND --> MPS["MultiPacService<br/>(com.android.multipacprocessor)"]
    BIND --> MXS["MultiProxyService<br/>(com.android.multiproxyhandler)"]
    PC -->|"new PacKey(url, netId)"| DL["PacDownloader.downloadPacScript()"]
    DL -->|"onPacScriptDownloaded()"| PC
    PC -->|"start pair"| MPS
    PC -->|"start pair"| MXS
    MXS -->|"local HTTP proxy for apps"| APP["App HTTP traffic"]
    MXS -->|"blocking FindProxyForURL()"| MPS
    PC -->|"setup complete"| PT
```

### 35.26.4 MultiProxyTracker 与 ConnectivityService 的集成

`ConnectivityService` 通过 `IProxyTracker` 接口访问新栈。旧版 `ProxyTracker` 和新版 `MultiProxyTracker`
（`packages/modules/Connectivity/service/src/com/android/server/connectivity/proxy/MultiProxyTracker.java`）
都实现了该接口，因此 ConnectivityService 的其余部分对实际使用的是哪一个没有感知。选择发生在构造时，由标志控制：

```java
// ConnectivityService.java
final boolean multiProxyEnabled =
        mDeps.isMultiProxyEnabled()
                && mResources.get().getBoolean(R.bool.config_enable_multi_proxy_system);
mProxyTracker = multiProxyEnabled
        ? mDeps.makeMultiProxyTracker(mContext, mHandler)
        : /* legacy ProxyTracker */ ...;
```

`isMultiProxyEnabled()` 返回 `com.android.tethering.flags.Flags.enableMultiProxySystem()`，因此必须同时设置 aconfig 标志和资源叠加（`config_enable_multi_proxy_system`）才能使用多代理路径；否则 ConnectivityService 回退到传统的单一 `ProxyTracker`。`MultiProxyTracker` 是 `IProxyTracker`，其 `updateNetworkProxy(network, newProxy, oldProxy)` 和 `updateDefaultNetworkState(...)` 回调最终按网络驱动 `PacCoordinator.startServingPacScript()`。它还充当 `MultiPacProxyInstalledListener`，一旦代理服务器运行且其 PAC 脚本加载完毕，`PacCoordinator` 会通知该监听器。

---
## 35.27 Mainline Supplicant

### 35.27.1 动机

传统的 `wpa_supplicant` 是一个厂商组件：它位于 vendor 分区，并通过 Wi-Fi supplicant HAL 访问。因此，修复 supplicant 缺陷或发布新的 Wi-Fi 功能需要 OEM 构建。Android 17 增加了第二个*可更新的* supplicant —— **mainline supplicant** —— 它内置在 Wi-Fi APEX（`com.android.wifi`）中，这样 Google 可以通过 Play 系统更新来更新它。

mainline supplicant **不**替换 vendor supplicant。它与 vendor supplicant 并行运行，并充当一个轻量级的前端：其根 AIDL 接口将大部分 STA/P2P 工作交给 vendor supplicant，而 mainline 二进制文件本身拥有一小部分不断演进的能力（当前：Wi-Fi Aware / NAN 接口管理和按用户身份）。这使得新的 supplicant 端代码可以在模块内发布，同时保留现有 vendor 行为不变。

### 35.27.2 wifi_mainline_supplicant 服务

该二进制文件由 `external/wpa_supplicant_8/wpa_supplicant/aidl/config/mainline_supplicant.rc` 中声明的 init 服务启动：

```
service wpa_supplicant_mainline /apex/com.android.wifi/bin/wpa_supplicant_mainline \
    -O/data/misc/wifi/mainline_supplicant/sockets -dd \
    -g@android:wpa_wlan0
    interface aidl wifi_mainline_supplicant
    class main
    user wifi
    group wifi net_raw net_admin
    capabilities NET_RAW NET_ADMIN
    socket wpa_wlan0 dgram 660 wifi wifi
    disabled
    oneshot
```

要点：可执行文件位于 `/apex/com.android.wifi/bin/`（在模块内，因此可更新）；它在 servicemanager 中注册，AIDL 实例名称为 `wifi_mainline_supplicant`；它以 `wifi` 用户身份运行，具有 `NET_RAW`/`NET_ADMIN` 能力；它是 `disabled oneshot`，因此 init 不会在启动时启动它——框架按需启动它。匹配的 SELinux 域在 `system/sepolicy/private/wifi_mainline_supplicant.te` 中定义。接口的 C++ 端在 `external/wpa_supplicant_8/wpa_supplicant/aidl/mainline_supplicant.cpp` 中实现。

### 35.27.3 IMainlineSupplicant

AIDL 契约位于 `packages/modules/Wifi/aidl/mainline_supplicant/android/system/wifi/mainline_supplicant/IMainlineSupplicant.aidl`，包名为 `android.system.wifi.mainline_supplicant`。它明确是一个*不稳定*接口（随模块而非平台一起发布），并且很小：

```java
interface IMainlineSupplicant {
    @PropagateAllowBlocking ISupplicant getVendorSupplicant();
    @PropagateAllowBlocking ISupplicantNanIface addNanInterface(in String ifaceName);
    void removeNanInterface(in String ifaceName);
    void setCurrentUserIdentity(in int userId);
}
```

- `getVendorSupplicant()` 返回标准的 vendor `ISupplicant` 根——这是如何将 STA 和 P2P 操作路由回 vendor supplicant 的方式。
- `addNanInterface()` / `removeNanInterface()` 注册和拆除 Wi-Fi Aware（NAN）接口（例如 `aware0`），并返回 vendor NAN iface 对象。
- `setCurrentUserIdentity()` 告诉 supplicant 哪个用户在前台，以便它可以加载该用户的凭据加密（CE）配置。

### 35.27.4 MainlineSupplicantAidlManager

框架端是 `MainlineSupplicantAidlManager`（`packages/modules/Wifi/service/java/com/android/server/wifi/MainlineSupplicantAidlManager.java`）。它通过一个小的 JNI shim 按名称解析 binder，该 shim 位于 `packages/modules/Wifi/service/java/com/android/server/wifi/mainline_supplicant/ServiceManagerWrapper.java`：

```java
// MainlineSupplicantAidlManager.java
private static final String MAINLINE_SUPPLICANT_SERVICE_NAME = "wifi_mainline_supplicant";

protected IMainlineSupplicant getNewServiceBinderMockable() {
    return IMainlineSupplicant.Stub.asInterface(
            ServiceManagerWrapper.waitForService(MAINLINE_SUPPLICANT_SERVICE_NAME));
}
```

`startDaemon()` 获取 binder，缓存由 `getVendorSupplicant()` 返回的 vendor `ISupplicant`，并链接一个死亡接收器；`terminate()` 要求 supplicant 退出，并等待一个 latch 以确认 binder 死亡。NAN 接口获取（`getWifiNanIface()`）包装了 `addNanInterface()`，并将结果作为 `AwareIfaceAidlSupplicantImpl` 传递给 Aware 栈。死亡回调被发布到 `WifiThreadRunner` 上，使管理器的状态保持单线程。

是否使用 mainline supplicant 由 `isServiceAvailable()` 决定，它需要满足多个条件：

```java
// MainlineSupplicantAidlManager.java
public static boolean isServiceAvailable(WifiContext context) {
    boolean isEnabledInOverlay = context.getResourceCache().getBoolean(
            com.android.wifi.resources.R.bool.config_wifiMainlineSupplicantEnabled);
    return isEnabledInOverlay && (Environment.isSdkAtLeastC() || hasPcFeature(context))
            && Flags.mainlineSupplicant()
            && Environment.isMainlineSupplicantBinaryInWifiApex()
            && !isUnsupportedDevice(context);
}
```

也就是说：一个资源叠加层（`config_wifiMainlineSupplicantEnabled`）启用它，平台是 Android 17+（或 PC 形态），`mainlineSupplicant` aconfig 标志打开，二进制文件确实存在于 Wi-Fi APEX 内部，并且设备不是由 `isUnsupportedDevice()` 排除的资源受限形态（手表、嵌入式、leanback/TV、汽车）。

### 35.27.5 HAL 选择：Mainline、Vendor 或 HIDL

第 35.3.5 节提到 `SupplicantStaIfaceHal.createStaIfaceHalMockable()` 按照偏好顺序选择一个后端。mainline supplicant 被置于该顺序的顶部：

```java
// SupplicantStaIfaceHal.java
if (SupplicantStaIfaceHalAidlMainlineImpl.isServiceAvailable(mContext)) {
    // AIDL Mainline implementation (supplicant shipped in the Wi-Fi APEX)
    return new SupplicantStaIfaceHalAidlMainlineImpl(...);
} else if (SupplicantStaIfaceHalAidlVendorImpl.serviceDeclared()) {
    // AIDL Vendor implementation (supplicant on the vendor partition)
    return new SupplicantStaIfaceHalAidlVendorImpl(...);
} else if (SupplicantStaIfaceHalHidlImpl.serviceDeclared()) {
    // Legacy HIDL implementation
    return new SupplicantStaIfaceHalHidlImpl(...);
}
```

mainline STA 实现（`packages/modules/Wifi/service/java/com/android/server/wifi/SupplicantStaIfaceHalAidlMainlineImpl.java`）及其 P2P 对应实现（`packages/modules/Wifi/service/java/com/android/server/wifi/p2p/SupplicantP2pIfaceHalAidlMainlineImpl.java`）都启动 mainline 守护进程，调用 `getVendorSupplicant()` 来获取 vendor `ISupplicant`，然后通过该 vendor 接口驱动普通的 STA/P2P 操作。仅 mainline 的功能（NAN 接口管理、当前用户身份）直接通过 `IMainlineSupplicant` 访问。因此，在启用了 mainline supplicant 的设备上，框架获得了一个可更新的 supplicant 进程，其 Aware/身份逻辑在模块中发布，而其 STA/P2P 机制仍然通过 vendor supplicant 运行。

---
## 35.28 NSD 服务访问选择器与本地网络权限

### 35.28.1 问题：本地网络可见性

直到最近，任何拥有 `INTERNET` 权限的应用都可以使用 NSD API 枚举本地网络上的每个 mDNS 服务——打印机、智能家居中心、电视、其他手机。这是一个重大的隐私泄露：某人家庭网络上的服务集合具有识别性。Android 17 通过一个新的运行时权限 `ACCESS_LOCAL_NETWORK` 以及一个**服务访问选择器（service-access picker）**来弥补这一漏洞：这是一个由用户驱动的白名单，允许应用访问其不具备全面发现权限的特定服务。

### 35.28.2 DiscoveryRequest 标志

`DiscoveryRequest`（位于 `packages/modules/Connectivity/framework-t/src/android/net/nsd/DiscoveryRequest.java`）新增了三个标志，用于告知 `NsdService` 当应用在未持有 `ACCESS_LOCAL_NETWORK` 权限的情况下发现服务时应如何行为：

- `FLAG_NO_PICKER` —— 从不显示选择器；若应用缺少该权限则失败。
- `FLAG_SHOW_PICKER` —— 强制显示选择器界面；选择后，即使没有权限，应用也被授予对所选服务的访问权限。
- `FLAG_USER_APPROVED_ONLY` —— 不显示任何内容；仅返回用户已为该应用批准的服务。

如果既未设置 `FLAG_NO_PICKER` 也未设置 `FLAG_SHOW_PICKER`，则默认行为取决于应用的权限以及 `USE_NSD_PICKER_WHEN_NO_LOCAL_NET_PERMISSION` 兼容性变更。

### 35.28.3 NsdService 中的实施

`NsdService`（位于 `packages/modules/Connectivity/service-t/src/com/android/server/NsdService.java`）通过 aconfig 标志 `FLAG_NSD_SERVICE_PICKER`（`mEnablePicker = mDeps.isAconfigFlagEnabled(FLAG_NSD_SERVICE_PICKER)`）来启用该功能。有两个重要的执行点：

- **发现（Discovery）**：`checkDiscoveryPermissionsAndPicker()` 根据请求标志和调用者的权限，决定是直接发现、拒绝还是启动选择器。当选择选择器路径时，`NsdService` 不会将原始结果传递给应用，而是通过 `PickerListener` 路由结果，其 `startPicker()` 会显示系统界面。
- **解析/注册回调（Resolve / register-callback）**：`checkQueryServicePermissions()` 在以下两种情况下允许操作：当调用者持有 `ACCESS_LOCAL_NETWORK` 时，或者当服务位于每个应用的白名单中时（`mAccessRepository.isServiceAllowed(uid, packageName, serviceName, serviceType)`）。

当用户选择某个服务时，`handleServiceSelected()` 将其记录：`mAccessRepository.addAllowedService(uid, packageName, serviceName, serviceType)`。在客户端连接/断开时，`NsdService` 调用 `loadPackage()` 和 `unloadPackage()`，以便仅在客户端活跃时才会将白名单载入内存。

### 35.28.4 ServiceAccessRepository 和 ServiceAccessDb

白名单本身分为一个内存存储库和一个基于 SQLite 的持久化存储，两者均位于 `packages/modules/Connectivity/service-t/src/com/android/server/connectivity/mdns/internal/` 下：

- `ServiceAccessRepository.java` 是内存缓存和协调器。它将每个 `(uid, packageName)` 映射到用户批准的 `(serviceName, serviceType)` 元组集合，保留“最后可见”时间戳用于 LRU 淘汰，限制每个客户端的条目数，并完全在 `NsdService` 的处理线程上运行（明确为非线程安全）。其主要方法包括 `addAllowedService()`、`isServiceAllowed()`、`loadPackage()`、`unloadPackage()`，以及一个 `maybeScheduleDatabaseMaintenance()`，用于清除已卸载包的条目。
- `ServiceAccessDb.java` 是持久化层：一个小型 SQLite 数据库（`NsdServiceAccess.db`），包含一个跟踪已知包的 `package` 表和一个保存已批准的 `(uid, package, serviceName, serviceType, last_seen_time)` 行的 `service_access` 表，并具有级联删除功能，以便卸载包时删除其授权记录。

访问控制决策路径说明：

```mermaid
graph TD
    APP["App: discoverServices(request)"] --> NSD["NsdService"]
    NSD --> CHK["checkDiscoveryPermissionsAndPicker()"]
    CHK -->|"has ACCESS_LOCAL_NETWORK"| DIRECT["Discover and deliver to app"]
    CHK -->|"FLAG_NO_PICKER, no permission"| FAIL["Reject"]
    CHK -->|"picker path"| PICK["PickerListener.startPicker()"]
    PICK --> UI["System picker UI"]
    UI -->|"user selects a service"| SEL["handleServiceSelected()"]
    SEL --> ADD["ServiceAccessRepository.addAllowedService()"]
    ADD --> DB["ServiceAccessDb (NsdServiceAccess.db)"]
    SEL -->|"return chosen service"| APP
    APP -->|"later: resolveService()"| QCHK["checkQueryServicePermissions()"]
    QCHK -->|"isServiceAllowed()? or has permission"| ALLOW["Allow resolve"]
```

### 35.28.5 NsdManager API

对于应用而言，`NsdManager`（位于 `packages/modules/Connectivity/framework-t/src/android/net/nsd/NsdManager.java`）新增了 `checkPermissionForService(serviceName, serviceType, executor, resultReceiver)`，以便应用在解析之前可以询问某个之前批准的服务是否仍然可访问。结果为 `SERVICE_PERMISSION_GRANTED` 或 `SERVICE_PERMISSION_DENIED`。这与 `DiscoveryRequest` 标志配合使用，使应用能够驱动整个流程：使用 `FLAG_USER_APPROVED_ONLY` 进行发现，如果关心的服务缺失，则使用 `FLAG_SHOW_PICKER` 重新发现以提示用户。

---
## 35.29 Wi-Fi USD：非同步服务发现（Unsynchronized Service Discovery）

NSD/mDNS（§35.28）通过现有 IP 网络发现服务。Android 17 增加了一种互补的发现机制，它在协议栈更底层运行，在任何 IP 连接建立之前即可工作：Wi-Fi 非同步服务发现（Unsynchronized Service Discovery, USD）。USD 是本章已介绍的 Wi-Fi Aware（NAN）家族成员（§35.25.1 将 `aware0` 映射至 `WifiAwareNetworkAgent`），它允许两台设备无需先建立网络、获取 IP 地址，或者——如名称所示——无需任何事先的时间和信道同步，即可在空中广播和查找服务。这使得它非常适合在刚进入范围内的新设备上快速查找服务。

其模型为发布/订阅（publish/subscribe）。*发布者（publisher）*设备广播一个命名的服务，*订阅者（subscriber）*设备搜索该服务；当订阅者接收到匹配的广播时，它会与发布者交换后续消息，以传递特定于服务的配置信息。该实现遵循 Wi-Fi Aware 规范 4.0 版本。

该特性在 Wifi 主线模块（mainline module）中作为一个新的系统服务呈现，而非位于 `frameworks/base`。管理器类为
`packages/modules/Wifi/framework/java/android/net/wifi/usd/UsdManager.java`，
注册在 `Context.WIFI_USD_SERVICE` 常量下（字符串值为 `"wifi_usd"`，声明于
`frameworks/base/core/java/android/content/Context.java:5484`）。由于 API 通过主线模块发布，管理器通过三种方式控制：

- 在 `UsdManager` 上使用 `@FlaggedApi(Flags.FLAG_USD)` 注解和 `@SystemApi` 可见性（`UsdManager.java:65-66`），因此它是一个仅限系统应用、受标志保护的 API。
- 最低 SDK 门槛：类上使用 `@RequiresApi(Build.VERSION_CODES.BAKLAVA)`，并且在
  `packages/modules/Wifi/framework/java/android/net/wifi/WifiFrameworkInitializer.java`
  中仅当 `Flags.usd() && Environment.isSdkAtLeastB()` 时才注册该服务。
- 设备能力门槛：除非设备资源 `config_deviceSupportsWifiUsd` 为 true，否则注册返回 `null`，因此在无法执行 USD 的硬件上，`getSystemService()` 不会产生 `UsdManager`。

`android.net.wifi.usd` 中的配套类描述了发现的形态：`PublishConfig`/`SubscribeConfig`（要广播或查找的内容）、
`PublishSession`/`SubscribeSession` 及其回调、`DiscoveryResult` 以及 `Characteristics`（设备 USD 限制，通过 `UsdManager.getCharacteristics()` 读取）。
`UsdManager` 还暴露了 `publish(...)`、`subscribe(...)` 以及发布者/订阅者可用性监听器
（`registerPublisherStatusListener`/`registerSubscriberStatusListener`），因为 USB 的可用性取决于并发的无线电使用情况。

服务端位于同一模块下的
`packages/modules/Wifi/service/java/com/android/server/wifi/usd/`：
`UsdService`（将 binder 发布到 `Context.WIFI_USD_SERVICE` 下的 `SystemService`），
`UsdServiceImpl`、`UsdRequestManager` 和 `UsdNativeManager`，后者驱动发现过程直至 Wi-Fi HAL。
因此，NSD 回答的是“我当前所在的网络上可以访问哪些服务”，而 USD 回答的是更早的问题“在还没有任何网络时，附近空中哪些设备和服务可用”——两者位于服务发现故事中的相邻层次。
## 35.30 APF：Android 数据包过滤器

本章至此的所有内容都假设应用处理器（Application Processor, AP）在唤醒状态下查看数据包。这个假设正是闲置设备耗电的根源。一部放在口袋里、连接着 Wi-Fi 的手机，仍然会持续收到一阵阵并非发往自身的组播和广播流量：mDNS 服务通告、SSDP/UPnP 发现、其他主机的 ARP 探针、IPv6 路由器宣告，以及网络上所有其他设备发出的各种杂乱对话。通常情况下，NIC 收到的每一帧都会唤醒 AP 脱离低功耗睡眠状态，仅仅为了让网络协议栈查看一下、判定无意义后丢弃。在繁忙的家庭或办公室网络中，这可能导致每分钟数百次不必要的唤醒，而唤醒是移动 SoC 在功耗方面代价最高的操作之一。

Android 数据包过滤器（Android Packet Filter, APF）就是为了赢回这部分功耗而生的。APF 将一个小型数据包过滤程序*下推到 Wi-Fi（或以太网）NIC 固件中*，这样固件自身就能判断传入的帧是否值得唤醒 AP。当 AP 保持睡眠时，无意义的组播和广播被丢弃；只有程序判定为「通过（PASS）」的帧才会向上冒泡并唤醒主机。常驻固件的解释器和字节码定义位于 Google APF 硬件项目的 `hardware/google/apf/` 目录下，而框架端负责生成此类程序的编译器则位于 NetworkStack 主线模块的 `packages/modules/NetworkStack/src/android/net/apf/` 目录中。

### 35.30.1 两大部分：解释器与生成器

APF 跨越两个代码库，两者必须就字节码约定达成一致：

- **解释器**是一个微小的、独立运行的 C 语言虚拟机，被编译进 NIC 固件（或供应商 HAL 垫片）。其参考实现在 `hardware/google/apf/next/apf_interpreter.c` 中，字节码和机器模型定义在 `hardware/google/apf/next/apf.h` 中。还保留了版本化快照（`v2/`、`v4/`、`v6/`、`v6.1/`），以便固件可以固定到某个已知修订版本。
- **生成器**是 NetworkStack 模块中的 Java 代码，它在运行时根据当前网络状态（设备自身的地址、组播过滤器设置、RA 过滤器、mDNS 卸载规则等）*编译*一个 APF 程序，并将生成的字节数组安装到固件中。

设备永远不会带有一个固定的过滤器。每当相关状态发生变化时，框架都会重新生成并重新安装该程序，因为程序将设备当前的 IP 地址和其他实时值作为字面字节嵌入了。

```mermaid
graph LR
    subgraph AP["Application Processor (can sleep)"]
        STATE["Network state<br/>(IPv4/IPv6 addrs,<br/>multicast filter,<br/>RA + mDNS rules)"]
        GEN["ApfFilter +<br/>ApfV4/V6/V61Generator<br/>(NetworkStack)"]
        STATE --> GEN
        GEN -->|"installPacketFilter(byte[], ...)"| CTRL["IApfController"]
    end

    subgraph NIC["NIC firmware (AP asleep)"]
        VM["apf_run() interpreter<br/>(apf_interpreter.c)"]
    end

    CTRL -->|"APF program bytes<br/>via Wi-Fi HAL"| VM
    PKT["Incoming Wi-Fi/Ethernet frame"] --> VM
    VM -->|"DROP: discard,<br/>AP stays asleep"| DROP["(dropped)"]
    VM -->|"PASS: deliver,<br/>wake AP"| HOST["Host network stack"]
    VM -.->|"transmit: build + send reply<br/>(ARP/ND/mDNS offload)"| PKT2["Reply frame"]
```

### 35.30.2 字节码机器模型

`hardware/google/apf/next/apf.h` 中的头注释精确地定义了抽象的机器。一台 APF 机器包含：

1. 一个只读的字节码指令程序。
2. 两个 32 位寄存器 `R0` 和 `R1`。
3. 十六个 32 位的临时内存槽位，在数据包之间清零。
4. 数据包的一个只读副本。
5. 一个可选的读写发送缓冲区（APFv6+），用于构建回复。

每条指令以一个字节开始：其高 5 位是操作码，接下来 2 位编码立即数长度（0、1、2 或 4 字节），最低位选择寄存器。指令集刻意保持精简：数据包加载（`ldb`/`ldh`/`ldw` 及其索引形式 `*x`）从数据包偏移处取出 1/2/4 字节放入寄存器；算术和位操作（`add`、`and`、`or`、`sh` 等）将寄存器与立即数或另一个寄存器结合；条件跳转（`jeq`、`jne`、`jgt`、`jlt`、`jset` 以及字节序列匹配 `jbsmatch`）将 `R0` 与某个值进行比较并分支。这些操作码在 `apf.h` 中枚举为 `*_OPCODE` 定义（例如 `LDB_OPCODE`、`JEQ_OPCODE`、`JBSMATCH_OPCODE`），并在 Java 端由 `packages/modules/NetworkStack/src/android/net/apf/BaseApfGenerator.java` 中的 `Opcodes` 枚举镜像。

解释器在每次运行前会预填充十六个内存槽位中的若干个，这样程序就不必重新计算常用值。根据 `apf.h` 中的槽位表（以及 `apf_interpreter.c` 顶部的 `memory_type` 联合体），槽位 13 保存计算出的 IPv4 头部长度，槽位 14 保存数据包总大小，槽位 15 保存程序安装后的*过滤器已用秒数*，这使得过滤器可以将某个数据包的频率限制为每 N 秒一次，或者使过期的规则失效。

「通过（PASS）」和「丢弃（DROP）」被编码为跳转到程序末尾之外，这使得核心循环保持无分支且简单。头注释明确说明了约定：跳转到程序末尾之后的一个字节意味着「将此数据包传递给 AP」，跳转到末尾之后的两个字节意味着「丢弃它」。解释器在其 `apf_interpreter.c` 调度循环顶部将其转换为返回码：`PASS`/`DROP`/`EXCEPTION` 宏分别解析为 `1`/`0`/`2`，`apf_run()` 返回其中之一。任何内部错误或断言失败都会被有意转换为 `PASS`（`ASSERT_RETURN` 返回 `EXCEPTION`，运行器在返回前将 `EXCEPTION` 重写为 `PASS`），因此一个有缺陷的或恶意的程序永远不会导致数据包被静默丢弃：如有疑问，唤醒 AP。APFv6 增加了一条发送路径：程序可以 `allocate` 一个发送缓冲区，将字节复制进去，然后 `transmit` 它；这就是固件如何代表 AP 回答 ARP 请求、IPv6 邻居请求以及卸载的 mDNS 查询，而无需唤醒 AP。主机端的 allocate/transmit 回调函数是 `hardware/google/apf/next/apf_interpreter.h` 中声明的 `apf_allocate_tx_buffer()` / `apf_transmit_tx_buffer()`。

配套的反汇编器（`hardware/google/apf/disassembler.c`）和汇编库（`hardware/google/apf/apflib.c`）允许开发者以可读的汇编形式读取已安装的程序，这在调试数据包为何被丢弃或未被丢弃时非常宝贵。

### 35.30.3 能力协商

在安装任何程序之前，框架必须了解固件实际能运行什么。这个契约是 `packages/modules/Connectivity/framework/src/android/net/apf/ApfCapabilities.java` 中的 `ApfCapabilities` 类，它携带三个字段：

- `apfVersionSupported`：固件实现的 APF 指令集版本，其中 `0` 表示完全不支持 APF。
- `maximumApfProgramSize`：可用于程序及其数据区域的 NIC RAM 字节数。
- `apfPacketFormat`：固件传递给过滤器的链路层帧格式（`ARPHRD_*` 常量之一；生成器目前只为 `ARPHRD_ETHER` 以太网帧格式生成代码）。

`IpClient.maybeCreateApfFilter()`（位于 `packages/modules/NetworkStack/src/android/net/ip/IpClient.java` 第 2936 行附近）读取这些能力，并决定是否以及如何构建一个过滤器。那里的逻辑值得注意：如果设备声明支持 APFv3+ 但暴露的 RAM 少于 1024 字节，`IpClient` 会将配置版本降级到 `2`，因为 APF 在 RAM 末尾保留的计数器区域会留给实际程序的空间太少。它也会拒绝为 `ARPHRD_ETHER` 之外的任何 `apfPacketFormat` 构建过滤器，因为生成器硬编码的数据包偏移量假设了以太网帧。完整填充的 `ApfConfiguration`（多播过滤器状态、RA 最小生命周期、ARP/ND/mDNS/IGMP/MLD 卸载标志以及 RAM 大小）随后被传递给 `ApfFilter.maybeCreate()`。

### 35.30.4 解释器与生成器的版本同步契约

由于解释器驻留在固件中，而生成器驻留在可更新的主线模块中，两者绝不能对某个操作码的含义产生分歧。契约是固件端 `apf_interpreter.c` 中 `apf_version()` 返回的版本号（目前是带日期的值 `20250228`），与框架端 `BaseApfGenerator.java` 中的版本常量相匹配：

```java
// This version number syncs up with APF_VERSION in hardware/google/apf/apf_interpreter.h
public static final int APF_VERSION_2 = 2;
public static final int APF_VERSION_3 = 3;
public static final int APF_VERSION_4 = 4;
public static final int APF_VERSION_6 = 6000;
public static final int APF_VERSION_61 = 6100;
```

生成器会选择固件能运行的最高能力程序格式。`ApfFilter.createApfGenerator()`（位于 `ApfFilter.java` 第 4187 行附近）根据协商的版本实例化 `ApfV61Generator`、`ApfV6Generator` 或 `ApfV4Generator`，通过 `useApfV61Generator()` / `useApfV6Generator()` 进行门控，这些方法会调用每个生成器的 `supportsVersion()` 检查（例如，`ApfV6Generator.supportsVersion()` 仅在 `version >= APF_VERSION_6` 时返回 true）。三者都派生自 `ApfV4GeneratorBase`，而 `BaseApfGenerator.requireApfVersion()` 在生成器代码试图发出协商版本固件无法执行的指令时会抛出 `IllegalInstructionException`。正是这个编译时保护机制，阻止了较新的 NetworkStack 向仅理解 APFv4 的固件发送 APFv6 操作码。

### 35.30.5 编译与安装程序

`ApfFilter.installNewProgram()`（位于 `ApfFilter.java` 第 4302 行附近）是编译加安装循环的核心。每当相关状态改变（新的 IP 地址、多播过滤器切换、新的路由器宣告、更新的 mDNS 卸载规则）时，它就会运行。流程如下：

1. 为协商的版本创建一个生成器（`createApfGenerator()`）。
2. 发出一个序言，然后逐步在程序预算允许的范围内尽可能多地添加过滤逻辑。代码明确规定了优先级：它首先为 mDNS 卸载规则保留空间（这样设备可以从固件回答服务查询，而无需唤醒），然后是 RA 过滤器，根据 `mMaximumApfProgramSize` 进行大小调整。如果某部分放不下，则从该程序中移除，而不是溢出 NIC RAM。
3. 调用 `gen.generate()` 将指令列表组装成最终的 `byte[]` 程序。
4. 将字节数据交给 `installPacketFilter()`，该方法通过 `IApfController` 接口调用 Wi-Fi HAL，由 HAL 将程序写入 NIC RAM。`IpClient` 根据程序是通过 `IpClient` 回调路径安装还是直接通过非 HAL API 安装，链接了两个控制器实现（`mIpClientApfController` 和 `mNonHalApfController`，位于 `IpClient.java` 第 1144 行附近）。任何安装失败时，过滤器都会记录一个 `QE_APF_INSTALL_FAILURE` 网络异常指标。

一个微妙但重要的细节是*时效性*：程序不是通用的。它将设备当前的单播 IPv4/IPv6 地址烘焙进 `jeq` 比较中，这样发往*这些*地址的广播/多播会被传递，而其他所有流量则被丢弃。当地址发生变化时，旧程序就过时了，必须再次运行 `installNewProgram()`。解释器预填充的「过滤器已用时」槽位（槽位 15）使得对时间敏感的规则（如 RA 生命周期检查和速率限制）能够推理当前程序已运行了多久，而无需框架按时重新安装。

最终效果是明确的分工：框架拥有对网络状态的全面可见性和可更新的代码路径，负责思考并编译出一个定制的程序；固件在 AP 休眠时，每帧只需运行几百字节的无分支字节码，决定「通过」或「丢弃」。这就是闲置的 Android 设备如何在不需要支付唤醒代价的情况下保持在网络上，处理那些它从未想要的流量而不被唤醒。
## 35.31 Wi-Fi RTT 与 802.11az 安全测距

Wi-Fi RTT（往返时间）允许设备通过计时 IEEE 802.11mc 定义的精细时间测量（FTM）帧交换，测量其到 Wi-Fi 接入点或其他设备的距离。该 API 自 Android 9 起就已存在：应用构建一个 `RangingRequest`，通过 `WifiRttManager` 提交，然后收到一个包含距离（毫米）和距离标准差的 `RangingResult` 对象列表。Android 17 保留了该 API，并增加了对较新的 IEEE 802.11az 测距修订版（包括其安全变体）的支持。

这些框架类位于 Wifi 主线模块的 `packages/modules/Wifi/framework/java/android/net/wifi/rtt/` 目录下。

### 35.31.1 测距请求路径

`WifiRttManager`
（`packages/modules/Wifi/framework/java/android/net/wifi/rtt/WifiRttManager.java`）
通过 `Context.getSystemService(WifiRttManager.class)` 获取，并且受 `android.hardware.wifi.rtt` 功能限制。测距请求可以通过两种方式指定对端：

- 通过 `ScanResult`（或 `ResponderConfig`），对接入点进行测距。
- 通过 `PeerHandle`，对另一个 Wi-Fi Aware（NAN）对端进行测距。`PeerHandle` 与本章前面 Aware 内容中描述的不透明 Aware 对端标识符相同；测距重用了它，因此已经通过 Aware 发现对端的应用可以在无需单独关联的情况下测量其距离。

`ResponderConfig`
（`.../rtt/ResponderConfig.java`）描述一个对端。对于 802.11az，它新增了一个 `supports80211azNtb` 字段，带有 `is80211azNtbSupported()` / Builder `set80211azNtbSupported()`（NTB = 非触发式测距），以及用于 Aware 场景的 `getPeerHandle()` / `setPeerHandle()` 和一个 `getSecureRangingConfig()` 访问器。`fromScanResult()` 工厂方法检查扫描结果的能力，当检测到 PASN 支持时，自动填充安全配置。

### 35.31.2 802.11az 安全测距：PASN 与帧保护

802.11mc 交换是未经身份验证的，因此附近的攻击者可以伪造 FTM 帧并谎报距离。802.11az 增加了预关联安全协商（Pre-Association Security Negotiation, PASN）：两个设备在测距之前运行轻量级认证密钥交换，然后保护测距帧。Android 17 通过两个新类公开此功能，这两个类均由 `secure_ranging` aconfig 标志保护（`packages/modules/Wifi/flags/wifi_flags.aconfig`）：

- `SecureRangingConfig`（`.../rtt/SecureRangingConfig.java`）包含每个会话的安全选项：`isSecureHeLtfEnabled()`（加密的 HE-LTF 长训练字段，防止观察者重放测距波形）、`isRangingFrameProtectionEnabled()` 以及要使用的 `PasnConfig`。
- `PasnConfig`（`.../rtt/PasnConfig.java`）保存身份验证参数：一组基本 AKM（`AKM_PASN`、`AKM_SAE`、`AKM_FT_*`、`AKM_FILS_*`）和成对密码（`CIPHER_CCMP_128`、`CIPHER_GCMP_256` 等）、可选的密码或 SSID，以及 PASN 恢复 cookie。静态辅助方法 `getBaseAkmsFromCapabilities()` 和 `getCiphersFromCapabilities()` 从扫描结果的能力字符串派生 AKM 和密码位掩码。

PASN 密钥缓存允许重复的测距会话跳过完整握手：当响应者无法立即接纳请求者时，它返回一个 *恢复 cookie* 和一个退避延迟，请求者在下次尝试时回显该 cookie。`RangingResult` 通过 `getPasnComebackCookie()` 和 `getPasnComebackAfterMillis()` 公开这两者，以及 `isRangingAuthenticated()`、`isRangingFrameProtected()` 和 `isSecureHeLtfEnabled()`，以便调用者可以判断给定的测量是否实际经过安全保护。

### 35.31.3 选择安全模式

`RangingRequest`
（`.../rtt/RangingRequest.java`）新增了一个安全模式，请求者可以通过 `Builder.setSecurityMode()` 设置：

| 模式 | 行为 |
|------|------|
| `SECURITY_MODE_OPEN` | 纯 802.11mc/az 测距，无身份验证 |
| `SECURITY_MODE_OPPORTUNISTIC` | 当两个对端都支持时使用安全测距，否则回退到开放模式 |
| `SECURITY_MODE_SECURE_AUTH` | 要求使用基本 AKM 进行身份验证的 PASN；丢弃无法执行的对端 |

`WifiRttManager.getRttCharacteristics()` 通过新的布尔键公布本地无线电的能力：`CHARACTERISTICS_KEY_BOOLEAN_NTB_INITIATOR`、`CHARACTERISTICS_KEY_BOOLEAN_SECURE_HE_LTF_SUPPORTED`、`CHARACTERISTICS_KEY_BOOLEAN_RANGING_FRAME_PROTECTION_SUPPORTED` 以及一个整型键 `CHARACTERISTICS_KEY_INT_MAX_SUPPORTED_SECURE_HE_LTF_PROTO_VERSION`。应用可以一次性读取这些信息，并决定请求 `SECURITY_MODE_SECURE_AUTH` 还是满足于机会性安全。

单个对端的决策路径：

```mermaid
flowchart TD
    A["RangingRequest with peer + security mode"] --> B["WifiRttManager.startRanging()"]
    B --> C{"Security mode?"}
    C -->|"SECURE_AUTH"| D{"Peer supports PASN?"}
    D -->|No| E["Drop peer from request"]
    D -->|Yes| F["PASN authenticated key exchange"]
    C -->|"OPPORTUNISTIC"| G{"Peer supports PASN?"}
    G -->|Yes| F
    G -->|No| H["Open 802.11mc/az FTM"]
    C -->|"OPEN"| H
    F --> I["Protected FTM with secure HE-LTF"]
    I --> J["RangingResult: authenticated, frame-protected"]
    H --> K["RangingResult: distance only"]
```
## 35.32 动手实践：网络调试

### 35.32.1 dumpsys connectivity

调试 Android 网络最强大的工具是 `dumpsys connectivity`。
它提供了整个连接状态的全貌快照。

```bash
# Full connectivity dump
adb shell dumpsys connectivity

# Short format (summary)
adb shell dumpsys connectivity --short

# Diagnostic mode
adb shell dumpsys connectivity --diag

# Just network information
adb shell dumpsys connectivity networks

# Just request information
adb shell dumpsys connectivity requests

# Traffic controller state
adb shell dumpsys connectivity trafficcontroller
```

**读懂输出：**

该 dump 包含以下几个部分：

1. **NetworkAgentInfo**：列出所有活跃网络及其能力、评分和验证状态：

```
NetworkAgentInfo [WIFI () - 100] {
  mNetworkCapabilities: [ Transports: WIFI Capabilities: INTERNET&NOT_METERED&NOT_RESTRICTED
    &TRUSTED&NOT_VPN&VALIDATED&NOT_ROAMING&FOREGROUND&NOT_CONGESTED&NOT_SUSPENDED
    &NOT_VCN_MANAGED LinkUpBandwidthKbps: 1048576 LinkDnBandwidthKbps: 1048576
    SignalStrength: -55 ]
  mLinkProperties: {InterfaceName: wlan0 LinkAddresses: [192.168.1.100/24,
    fe80::1234:5678:abcd:ef01/64] DnsAddresses: [192.168.1.1] Domains: null
    MTU: 1500 Routes: [0.0.0.0/0 -> 192.168.1.1 wlan0,
    192.168.1.0/24 -> 0.0.0.0 wlan0]}
  mScore: Score(70 ; Policies : TRANSPORT_PRIMARY)
  Validated: true
}
```

2. **Network requests**：显示应用已请求的内容：

```
NetworkRequest [ REQUEST id=1, [ Capabilities: INTERNET&NOT_RESTRICTED
  &TRUSTED&NOT_VPN ] ]
```

3. **Default network**：当前选中的默认网络

### 35.32.2 dumpsys wifi

```bash
# Full Wi-Fi dump
adb shell dumpsys wifi

# Specific sections
adb shell dumpsys wifi scan    # Scan results
adb shell dumpsys wifi config  # Saved networks
```

Wi-Fi dump 中的关键信息：

- 当前连接状态与 RSSI
- 扫描结果及信道信息
- 已保存的网络配置
- SoftAP 状态
- 连接历史与失败原因

### 35.32.3 dumpsys netd

```bash
# netd status
adb shell dumpsys netd

# Network routing tables
adb shell ip rule show
adb shell ip route show table all

# iptables rules
adb shell iptables -L -v -n
adb shell ip6tables -L -v -n
```

### 35.32.4 DNS 调试

```bash
# DNS resolver state
adb shell dumpsys dnsresolver

# Test DNS resolution
adb shell nslookup example.com

# Check private DNS status
adb shell settings get global private_dns_mode
adb shell settings get global private_dns_specifier
```

### 35.32.5 网络诊断命令

```bash
# Check connectivity
adb shell ping -c 4 8.8.8.8
adb shell ping6 -c 4 2001:4860:4860::8888

# Trace route
adb shell traceroute 8.8.8.8

# Check interface status
adb shell ifconfig
adb shell ip addr show
adb shell ip link show

# Monitor network events
adb shell logcat -s ConnectivityService:V NetworkMonitor:V Vpn:V

# Check active connections
adb shell cat /proc/net/tcp
adb shell cat /proc/net/tcp6

# Network statistics
adb shell cat /proc/net/dev
```

### 35.32.6 ConnectivityDiagnosticsManager

对于程序化网络诊断，Android 提供了
`ConnectivityDiagnosticsManager` API：

```java
// Register for connectivity diagnostics
ConnectivityDiagnosticsManager cdm = context.getSystemService(
        ConnectivityDiagnosticsManager.class);

NetworkRequest request = new NetworkRequest.Builder()
        .addCapability(NET_CAPABILITY_INTERNET)
        .build();

cdm.registerConnectivityDiagnosticsCallback(
        request, executor,
        new ConnectivityDiagnosticsCallback() {
            @Override
            public void onConnectivityReportAvailable(
                    ConnectivityReport report) {
                // Analyze report
                Bundle additional = report.getAdditionalInfo();
                int probesAttempted = additional.getInt(
                    KEY_NETWORK_PROBES_ATTEMPTED_BITMASK);
                int probesSucceeded = additional.getInt(
                    KEY_NETWORK_PROBES_SUCCEEDED_BITMASK);
            }

            @Override
            public void onDataStallSuspected(DataStallReport report) {
                int method = report.getDetectionMethod();
                if (method == DETECTION_METHOD_DNS_EVENTS) {
                    // DNS-based data stall
                } else if (method == DETECTION_METHOD_TCP_METRICS) {
                    // TCP-based data stall
                }
            }
        });
```

### 35.32.7 模拟网络条件

为测试目的，Android 提供了多种工具来模拟网络条件：

```bash
# Enable/disable Wi-Fi
adb shell svc wifi enable
adb shell svc wifi disable

# Enable/disable mobile data
adb shell svc data enable
adb shell svc data disable

# Set network speed limit (emulator only)
adb shell cmd connectivity set-bandwidth-limit <interface> <kbps>

# Simulate captive portal
adb shell settings put global captive_portal_mode 0  # Disable detection
adb shell settings put global captive_portal_mode 1  # Enable (prompt)

# Test VPN
adb shell dumpsys connectivity --diag
```

### 35.32.8 读取 BPF 映射

针对基于 BPF 的流量控制进行高级调试：

```bash
# Dump tethering BPF stats
adb shell dumpsys tethering

# View BPF program status
adb shell cat /sys/fs/bpf/

# Check traffic controller maps
adb shell dumpsys connectivity trafficcontroller
```

### 35.32.9 常见调试场景

**场景 1：网络已连接但无法上网**

```bash
# 1. Check network validation state
adb shell dumpsys connectivity | grep -A5 "Validated"

# 2. Check DNS resolution
adb shell nslookup www.google.com

# 3. Check routing
adb shell ip route get 8.8.8.8

# 4. Check captive portal
adb shell dumpsys connectivity | grep "CAPTIVE_PORTAL"

# 5. Check iptables for blocked traffic
adb shell iptables -L fw_OUTPUT -v -n
```

**场景 2：VPN 无法工作**

```bash
# 1. Check VPN state
adb shell dumpsys connectivity | grep -A10 "VPN"

# 2. Check TUN interface
adb shell ip addr show tun0

# 3. Check routing rules
adb shell ip rule show

# 4. Check VPN-specific routing table
adb shell ip route show table <vpn-netid>

# 5. Check UID routing
adb shell dumpsys connectivity | grep "UidRange"
```

**场景 3：Wi-Fi 速度慢**

```bash
# 1. Check signal strength
adb shell dumpsys wifi | grep "RSSI"

# 2. Check link speed
adb shell dumpsys wifi | grep "Link speed"

# 3. Check for data stalls
adb shell dumpsys connectivity --diag | grep "DataStall"

# 4. Check for channel congestion
adb shell dumpsys wifi scan | grep "freq"

# 5. Check bandwidth estimates
adb shell dumpsys connectivity | grep "Bandwidth"
```

**场景 4：热点分享问题**

```bash
# 1. Check tethering state
adb shell dumpsys tethering

# 2. Check upstream network
adb shell dumpsys tethering | grep "upstream"

# 3. Check NAT rules
adb shell iptables -t nat -L -v -n

# 4. Check DHCP server
adb shell dumpsys tethering | grep "DHCP"

# 5. Check IP forwarding
adb shell cat /proc/sys/net/ipv4/ip_forward
```

### 35.32.10 网络日志与追踪

为进行更深层次的分析，启用详细日志：

```bash
# Enable verbose connectivity logging
adb shell setprop log.tag.ConnectivityService VERBOSE
adb shell setprop log.tag.NetworkMonitor VERBOSE
adb shell setprop log.tag.DnsResolver VERBOSE
adb shell setprop log.tag.Vpn VERBOSE

# Monitor specific tags
adb logcat -s ConnectivityService:V NetworkAgent:V \
    NetworkMonitor:V WifiService:V ClientModeImpl:V

# Enable netd debug logging
adb shell setprop log.tag.Netd VERBOSE
```

### 35.32.11 开发者选项：网络设置

「设置」应用提供了几个与网络相关的开发者选项：

| 设置项 | 效果 |
|--------|------|
| Wi-Fi 详细日志记录 | 启用详细的 Wi-Fi 日志 |
| 移动数据始终保持活跃 | Wi-Fi 开启时仍保持蜂窝网络激活 |
| USB 配置 | 选择 USB 共享网络模式 |
| 网络诊断 | 运行连接性测试 |

### 35.32.12 程序化网络测试

```java
// Test if a specific network has connectivity
ConnectivityManager cm = context.getSystemService(ConnectivityManager.class);
Network activeNetwork = cm.getActiveNetwork();
NetworkCapabilities caps = cm.getNetworkCapabilities(activeNetwork);

if (caps != null) {
    boolean hasInternet = caps.hasCapability(
            NetworkCapabilities.NET_CAPABILITY_INTERNET);
    boolean isValidated = caps.hasCapability(
            NetworkCapabilities.NET_CAPABILITY_VALIDATED);
    boolean isMetered = !caps.hasCapability(
            NetworkCapabilities.NET_CAPABILITY_NOT_METERED);

    Log.d(TAG, "Internet: " + hasInternet
            + ", Validated: " + isValidated
            + ", Metered: " + isMetered);
}

// Request a specific network type
NetworkRequest wifiRequest = new NetworkRequest.Builder()
        .addTransportType(NetworkCapabilities.TRANSPORT_WIFI)
        .addCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)
        .build();

cm.requestNetwork(wifiRequest, new ConnectivityManager.NetworkCallback() {
    @Override
    public void onAvailable(@NonNull Network network) {
        // Wi-Fi network is available
        // Bind socket to this network:
        network.bindSocket(socket);
    }

    @Override
    public void onLost(@NonNull Network network) {
        // Wi-Fi network lost
    }

    @Override
    public void onCapabilitiesChanged(@NonNull Network network,
            @NonNull NetworkCapabilities caps) {
        // Capabilities changed (e.g., validated, signal strength)
        int signalStrength = caps.getSignalStrength();
    }

    @Override
    public void onLinkPropertiesChanged(@NonNull Network network,
            @NonNull LinkProperties lp) {
        // IP config changed
        List<InetAddress> dnsServers = lp.getDnsServers();
    }
});
```

---
## 总结

Android 的网络连接栈是一个深度分层的系统，它将 Java 框架服务、原生守护进程、eBPF 程序和 Linux 内核子系统整合成一个有机整体。关键的架构要点如下：

1. **ConnectivityService 是编排器**：所有网络管理都通过这一单一服务进行，该服务维护所有网络、请求及其匹配的全局视图。

2. **NetworkAgent 是网络抽象层**：每种传输方式（Wi-Fi、蜂窝、VPN）都通过这个统一接口与 ConnectivityService 通信，从而实现与传输方式无关的网络管理。

3. **Mainline 模块化提升敏捷性**：关键网络组件（Connectivity、NetworkStack、Wi-Fi、DnsResolver）作为可独立更新的 APEX 模块发布，将安全修复与平台 OTA 解耦。

4. **eBPF 正在取代 iptables**：现代 Android 越来越多地使用 BPF 程序进行流量控制，相比传统的 iptables 链，提供了更好的性能和更灵活的策略执行。

5. **按网络隔离是基础**：netId/fwmark 机制确保路由、DNS 和防火墙规则正确地作用于单个网络，从而支持每应用 VPN 和多网络连接等特性。

6. **安全是分层的**：从网络安全配置（应用层）到加密 DNS（传输层）再到防火墙规则（网络层），Android 应用纵深防御来保护网络通信。

网络栈仍在快速演进。最近的增强包括 Wi-Fi 7 MLO 支持、卫星连接、Thread 网状网络以及用于加密 DNS 的 DoH。Android 17 通过以下方式将模块化推进到原生代码中：*mainline supplicant*（在 Wi-Fi APEX 内部交付的可更新 `wpa_supplicant`）；通过 `PacCoordinator` 以及驻留在 APEX 中的 MultiPacService/MultiProxyService 重新设计代理栈，以支持每个网络/用户/UID 的多个并发 PAC 脚本；并在新的 `ACCESS_LOCAL_NETWORK` 权限背后添加了一个由用户驱动的每应用 NSD 服务访问选择器。这种模块化架构确保这些特性无需等待完整的平台升级即可交付给用户。

### 关键源文件参考

| 文件 | 路径 |
|------|------|
| ConnectivityService | `packages/modules/Connectivity/service/src/com/android/server/ConnectivityService.java` |
| NetworkAgent | `packages/modules/Connectivity/framework/src/android/net/NetworkAgent.java` |
| NetworkFactory | `packages/modules/Connectivity/staticlibs/device/android/net/NetworkFactory.java` |
| NetworkCapabilities | `packages/modules/Connectivity/framework/src/android/net/NetworkCapabilities.java` |
| NetworkRequest | `packages/modules/Connectivity/framework/src/android/net/NetworkRequest.java` |
| ClientModeImpl | `packages/modules/Wifi/service/java/com/android/server/wifi/ClientModeImpl.java` |
| WifiServiceImpl | `packages/modules/Wifi/service/java/com/android/server/wifi/WifiServiceImpl.java` |
| WifiNative | `packages/modules/Wifi/service/java/com/android/server/wifi/WifiNative.java` |
| SoftApManager | `packages/modules/Wifi/service/java/com/android/server/wifi/SoftApManager.java` |
| NetdNativeService | `system/netd/server/NetdNativeService.h` |
| Controllers | `system/netd/server/Controllers.cpp` |
| BandwidthController | `system/netd/server/BandwidthController.cpp` |
| FirewallController | `system/netd/server/FirewallController.cpp` |
| NetworkController | `system/netd/server/NetworkController.cpp` |
| DnsResolver | `packages/modules/DnsResolver/DnsResolver.cpp` |
| DnsTlsTransport | `packages/modules/DnsResolver/DnsTlsTransport.cpp` |
| PrivateDnsConfiguration | `packages/modules/DnsResolver/PrivateDnsConfiguration.cpp` |
| Vpn | `frameworks/base/services/core/java/com/android/server/connectivity/Vpn.java` |
| Tethering | `packages/modules/Connectivity/Tethering/src/com/android/networkstack/tethering/Tethering.java` |
| BpfCoordinator | `packages/modules/Connectivity/Tethering/src/com/android/networkstack/tethering/BpfCoordinator.java` |
| IpServer | `packages/modules/Connectivity/Tethering/src/android/net/ip/IpServer.java` |
| NetworkMonitor | `packages/modules/NetworkStack/src/com/android/server/connectivity/NetworkMonitor.java` |
| NetworkSecurityConfig | `frameworks/base/packages/NetworkSecurityConfig/platform/src/android/security/net/config/NetworkSecurityConfig.java` |
| XmlConfigSource | `frameworks/base/packages/NetworkSecurityConfig/platform/src/android/security/net/config/XmlConfigSource.java` |
| PacCoordinator | `packages/modules/Connectivity/service/src/com/android/server/connectivity/proxy/PacCoordinator.java` |
| MultiProxyTracker | `packages/modules/Connectivity/service/src/com/android/server/connectivity/proxy/MultiProxyTracker.java` |
| IMultiProxyService | `packages/modules/Connectivity/commercial/pac/multiproxyhandler/src/com/android/multiproxyhandler/IMultiProxyService.aidl` |
| IMainlineSupplicant | `packages/modules/Wifi/aidl/mainline_supplicant/android/system/wifi/mainline_supplicant/IMainlineSupplicant.aidl` |
| MainlineSupplicantAidlManager | `packages/modules/Wifi/service/java/com/android/server/wifi/MainlineSupplicantAidlManager.java` |
| NsdService | `packages/modules/Connectivity/service-t/src/com/android/server/NsdService.java` |
| ServiceAccessRepository | `packages/modules/Connectivity/service-t/src/com/android/server/connectivity/mdns/internal/ServiceAccessRepository.java` |