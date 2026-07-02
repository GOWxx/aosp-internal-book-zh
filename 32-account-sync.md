# 第 32 章：账户与同步框架（Account and Sync Framework）

Android 的账户与同步框架提供了两个紧密耦合的子系统：用于凭据存储和认证令牌管理的 **AccountManager**，以及用于调度和执行后台数据同步的 **SyncManager**。两者共同构成了每个与远程服务器同步数据的应用的基础——从电子邮件和联系人到企业 MDM 与第三方云服务。

本章从面向应用的 `AccountManager` 和 `ContentResolver.requestSync()` API 出发，经过系统服务实现（`AccountManagerService` 和 `SyncManager`），深入到底层数据库存储与 JobScheduler 集成，追踪整个架构。
## 32.1 AccountManager 架构

### 32.1.1 三层设计

账户子系统遵循 AOSP 的标准分层架构：

1. **框架 API（Java）**——`android.accounts.AccountManager` 是面向应用的类，提供账户发现、凭据管理和认证令牌（auth token）检索功能。
2. **系统服务**——`AccountManagerService` 运行于 `system_server` 内部，实现 `IAccountManager` AIDL 接口。它负责管理账户数据库、认证器绑定（authenticator bindings）和令牌缓存（token cache）。
3. **认证器插件**——第三方或 OEM 提供的 `AbstractAccountAuthenticator` 实现，负责处理每种账户类型的实际凭据验证和令牌生成。

```
Source paths (key files):
  AccountManager ................. frameworks/base/core/java/android/accounts/AccountManager.java
  Account ........................ frameworks/base/core/java/android/accounts/Account.java
  AbstractAccountAuthenticator ... frameworks/base/core/java/android/accounts/AbstractAccountAuthenticator.java
  IAccountManager.aidl ........... frameworks/base/core/java/android/accounts/IAccountManager.aidl
  IAccountAuthenticator.aidl ..... frameworks/base/core/java/android/accounts/IAccountAuthenticator.aidl
  AccountManagerService .......... frameworks/base/services/core/java/com/android/server/accounts/AccountManagerService.java
  AccountsDb ..................... frameworks/base/services/core/java/com/android/server/accounts/AccountsDb.java
  TokenCache ..................... frameworks/base/services/core/java/com/android/server/accounts/TokenCache.java
  AccountAuthenticatorCache ...... frameworks/base/services/core/java/com/android/server/accounts/AccountAuthenticatorCache.java
```

### 32.1.2 架构图

```mermaid
graph TD
    subgraph "Application Process"
        APP[Application Code]
        AM[AccountManager]
    end

    subgraph "system_server Process"
        AMS["AccountManagerService<br/>IAccountManager.Stub"]
        ADB["AccountsDb<br/>accounts.db"]
        TC["TokenCache<br/>LRU in-memory"]
        AAC["AccountAuthenticatorCache<br/>RegisteredServicesCache"]
    end

    subgraph "Authenticator Process"
        AAB["AbstractAccountAuthenticator<br/>e.g., Google, Exchange"]
        AUTH_SVC[AuthenticatorService]
    end

    APP -->|getAuthToken / addAccount| AM
    AM -->|Binder IPC| AMS
    AMS -->|query / insert| ADB
    AMS -->|get / put| TC
    AMS -->|discover authenticators| AAC
    AMS -->|bind + IPC| AUTH_SVC
    AUTH_SVC --> AAB
    AAB -->|token / credentials| AMS
    AMS -->|AccountManagerFuture| AM
    AM -->|callback / result| APP
```

### 32.1.3 AccountManager——应用程序入口点

通过 `Context.getSystemService(Context.ACCOUNT_SERVICE)` 获取 `AccountManager`。它使用 `@SystemService(Context.ACCOUNT_SERVICE)` 注解：

```
Source: frameworks/base/core/java/android/accounts/AccountManager.java
```

该类提供同步和异步操作。大多数方法返回一个 `AccountManagerFuture<Bundle>`，可通过回调或阻塞的 `getResult()` 使用：

| 方法 | 用途 | 返回值 |
|--------|---------|---------|
| `getAccounts()` | 获取设备上的所有账户 | `Account[]` |
| `getAccountsByType(type)` | 获取特定类型的账户 | `Account[]` |
| `getAccountsByTypeAndFeatures(...)` | 按类型和特性筛选 | Future |
| `addAccount(type, ...)` | 启动 UI 添加新账户 | Future（包含 KEY_INTENT 的 Bundle） |
| `removeAccount(account, ...)` | 移除账户 | Future |
| `getAuthToken(account, type, ...)` | 获取认证令牌 | Future（包含 KEY_AUTHTOKEN 的 Bundle） |
| `invalidateAuthToken(type, token)` | 使缓存的令牌失效 | void |
| `setAuthToken(account, type, token)` | 手动设置令牌 | void |
| `getPassword(account)` | 获取账户密码（仅限调用者） | String |
| `setPassword(account, password)` | 设置账户密码 | void |
| `addAccountExplicitly(account, password, extras)` | 无 UI 添加账户 | boolean |
| `setUserData(account, key, value)` | 存储每个账户的键值数据 | void |
| `getUserData(account, key)` | 获取每个账户的数据 | String |
| `addOnAccountsUpdatedListener(...)` | 监听账户变化 | void |

### 32.1.4 账户数据模型

`Account` 类是一个简单的值类型，包含两个字段：

```java
// From frameworks/base/core/java/android/accounts/Account.java
public class Account implements Parcelable {
    public final String name;  // e.g., "user@gmail.com"
    public final String type;  // e.g., "com.google"
}
```

`type` 字段是连接账户与其认证器的关键标识符。它必须与认证器 XML 元数据中声明的 `android:accountType` 属性一致。

相关类型：

| 类 | 用途 |
|-------|---------|
| `Account` | 账户名 + 类型对 |
| `AccountAndUser` | 账户 + 用户 ID（内部使用） |
| `AuthenticatorDescription` | 已注册认证器的元数据 |
| `AccountAuthenticatorResponse` | 将结果返回给服务的回调通道 |

### 32.1.5 账户可见性

Android 8.0+ 引入了账户可见性（account visibility），用于控制哪些应用可以查看哪些账户。这取代了笼统的 `GET_ACCOUNTS` 权限模型：

| 可见性级别 | 常量 | 含义 |
|------------------|----------|---------|
| 不可见 | `VISIBILITY_NOT_VISIBLE` | 应用无法看到此账户 |
| 用户管理 | `VISIBILITY_USER_MANAGED_VISIBLE` | 如果用户授予权限则可见 |
| 可见 | `VISIBILITY_VISIBLE` | 始终对该应用可见 |
| 未定义 | `VISIBILITY_UNDEFINED` | 回退到认证器默认设置 |

```java
// Set visibility for a specific account + package
accountManager.setAccountVisibility(
    account,
    "com.example.app",
    AccountManager.VISIBILITY_VISIBLE
);

// Check visibility
int visibility = accountManager.getAccountVisibility(
    account,
    "com.example.app"
);
```

### 32.1.6 AccountManagerFuture——异步结果模式

大多数 `AccountManager` 方法返回一个 `AccountManagerFuture<Bundle>`，它封装了异步操作：

```
Source: frameworks/base/core/java/android/accounts/AccountManagerFuture.java
        frameworks/base/core/java/android/accounts/AccountManagerCallback.java
```

```java
// Callback-based usage
accountManager.getAuthToken(
    account, "oauth2:email", null, activity,
    new AccountManagerCallback<Bundle>() {
        @Override
        public void run(AccountManagerFuture<Bundle> future) {
            try {
                Bundle result = future.getResult();
                String token = result.getString(AccountManager.KEY_AUTHTOKEN);
                // Use the token
            } catch (AuthenticatorException | OperationCanceledException |
                     IOException e) {
                // Handle error
            }
        }
    },
    handler
);

// Blocking usage (must NOT be called on UI thread)
Bundle result = accountManager.getAuthToken(
    account, "oauth2:email", null, activity,
    null,  // no callback
    null   // no handler
).getResult();  // Blocks until complete
String token = result.getString(AccountManager.KEY_AUTHTOKEN);
```

结果 `Bundle` 使用以下标准键常量：

| 键常量 | 类型 | 描述 |
|-------------|------|-------------|
| `KEY_ACCOUNT_NAME` | String | 账户名称 |
| `KEY_ACCOUNT_TYPE` | String | 账户类型 |
| `KEY_AUTHTOKEN` | String | 认证令牌 |
| `KEY_INTENT` | Intent | 用于用户交互的 UI 意图 |
| `KEY_BOOLEAN_RESULT` | boolean | 布尔结果（hasFeatures 等） |
| `KEY_ERROR_CODE` | int | 来自认证器的错误码 |
| `KEY_ERROR_MESSAGE` | String | 来自认证器的错误消息 |
| `KEY_USERDATA` | Bundle | 每个账户的用户数据 |

### 32.1.7 账户变化监听器

应用可以注册以在账户发生变化时接收通知：

```java
// Register for account changes
accountManager.addOnAccountsUpdatedListener(
    new OnAccountsUpdateListener() {
        @Override
        public void onAccountsUpdated(Account[] accounts) {
            // Called when accounts are added, removed, or renamed
            for (Account account : accounts) {
                Log.i(TAG, "Account: " + account.name +
                    " (" + account.type + ")");
            }
        }
    },
    handler,            // Handler for callback delivery
    true                // updateImmediately -- fire callback now with current accounts
);

// Type-filtered listener (API 26+)
accountManager.addOnAccountsUpdatedListener(
    listener,
    handler,
    true,
    new String[]{"com.google"}  // Only notify for Google accounts
);
```

内部，`AccountManagerService` 为每个用户维护一个 `RemoteCallbackList<IAccountManagerResponse>`，并在账户发生变化时传递更新。

### 32.1.8 账户意图广播

当账户被添加、移除或修改时，`AccountManagerService` 会发送广播：

| 广播 | 触发条件 |
|-----------|---------|
| `AccountManager.LOGIN_ACCOUNTS_CHANGED_ACTION` | 账户添加/移除 |
| `AccountManager.ACTION_ACCOUNT_REMOVED` | 特定账户被移除（定向） |
| `AccountManager.ACTION_VISIBLE_ACCOUNTS_CHANGED` | 可见性发生变化 |

这些广播允许应用（尤其是同步适配器）无需轮询即可对账户变化做出响应。

---
## 32.2 AccountManagerService

### 32.2.1 服务注册

`AccountManagerService` 是一个系统服务，在 `system_server` 启动期间启动。它实现了 `IAccountManager` AIDL 接口：

```
Source: frameworks/base/services/core/java/com/android/server/accounts/AccountManagerService.java
```

该服务作为 `SystemService` 生命周期参与者注册：

```java
// Simplified registration flow in SystemServer
public final class AccountManagerService extends IAccountManager.Stub
        implements RegisteredServicesCacheListener<AuthenticatorDescription> {

    public static class Lifecycle extends SystemService {
        private AccountManagerService mService;

        @Override
        public void onStart() {
            mService = new AccountManagerService(getContext());
            publishBinderService(Context.ACCOUNT_SERVICE, mService);
        }

        @Override
        public void onUserUnlocking(TargetUser user) {
            mService.onUserUnlocked(user);
        }
    }
}
```

### 32.2.2 按用户存储账户

`AccountManagerService` 为每个 Android 用户维护独立的账户数据。数据存储在每位用户的两个数据库中：

```mermaid
graph TD
    subgraph "User 0 (Owner)"
        DE0["DE Database<br/>/data/system_de/0/accounts_de.db<br/>Accounts, grants, visibility"]
        CE0["CE Database<br/>/data/system_ce/0/accounts_ce.db<br/>Passwords, auth tokens, extras"]
    end

    subgraph "User 10 (Work Profile)"
        DE10["DE Database<br/>/data/system_de/10/accounts_de.db"]
        CE10["CE Database<br/>/data/system_ce/10/accounts_ce.db"]
    end

    AMS[AccountManagerService] --> DE0
    AMS --> CE0
    AMS --> DE10
    AMS --> CE10
```

设备加密（Device-Encrypted，DE）和凭据加密（Credential-Encrypted，CE）存储之间的划分遵循 Android 的直接启动（Direct Boot）模型：

| 存储 | 可用时间 | 内容 |
|---------|-----------|----------|
| **DE**（`accounts_de.db`） | 设备启动后 | 账户名称、类型、授权、可见性 |
| **CE**（`accounts_ce.db`） | 用户解锁后 | 密码、身份验证令牌、用户数据 |

```
Source: frameworks/base/services/core/java/com/android/server/accounts/AccountsDb.java
```

### 32.2.3 AccountsDb 模式

`AccountsDb` 类管理 SQLite 数据库。关键表：

```
Source: frameworks/base/services/core/java/com/android/server/accounts/AccountsDb.java
```

**CE 数据库表：**

| 表 | 列 | 用途 |
|-------|---------|---------|
| `accounts` | `_id`、`name`、`type`、`password`、`previous_name`、`last_password_entry_time_millis_epoch` | 核心账户存储 |
| `authtokens` | `_id`、`accounts_id`、`type`、`authtoken` | 缓存的身份验证令牌 |
| `extras` | `_id`、`accounts_id`、`key`、`value` | 每个账户的键值对用户数据 |

**DE 数据库表：**

| 表 | 列 | 用途 |
|-------|---------|---------|
| `accounts` | `_id`、`name`、`type` | 账户列表（不含凭据） |
| `grants` | `accounts_id`、`auth_token_type`、`uid` | 按 UID 的令牌访问授权 |
| `visibility` | `accounts_id`、`_package`、`value` | 按包名的账户可见性 |
| `shared_accounts` | `_id`、`name`、`type` | 跨配置文件的共享账户 |
| `meta` | `key`、`value` | 服务元数据 |
| `debug_table` | 多种 | 调试/审计信息 |

### 32.2.4 UserAccounts——按用户状态

在内部，`AccountManagerService` 为每个用户维护一个 `UserAccounts` 对象。该对象包含：

```java
// Simplified from AccountManagerService.java
static class UserAccounts {
    final int userId;
    final AccountsDb accountsDb;       // Database access
    final HashMap<Pair<Pair<Account, String>, Integer>, /* ... */>
        credentialsPermissionNotificationIds;  // Pending permission notifications
    final HashMap<Account, HashMap<String, String>> userDataCache;  // In-memory cache
    final HashMap<Account, HashMap<String, String>> authTokenCache; // In-memory cache
    final TokenCache tokenCache;       // LRU token cache
    final Object cacheLock;            // Synchronization
    final Object dbLock;               // Database lock
}
```

### 32.2.5 令牌缓存

`TokenCache` 提供了一个针对身份验证令牌的内存 LRU 缓存，以避免对验证器（authenticator）的重复调用：

```
Source: frameworks/base/services/core/java/com/android/server/accounts/TokenCache.java
```

```java
// From TokenCache.java
class TokenCache {
    private static final int MAX_CACHE_CHARS = 64000;

    static class Value {
        public final String token;
        public final long expiryEpochMillis;
    }

    private static class Key {
        public final Account account;
        public final String packageName;
        public final String tokenType;
        public final byte[] sigDigest;  // Package signing certificate digest
    }

    // LRU cache evicts when total token chars exceed MAX_CACHE_CHARS
}
```

缓存键包含包签名证书摘要，确保授予一个应用的令牌不会被另一个应用（即使包名相同）获取（防止签名欺骗）。

### 32.2.6 验证器的发现与绑定

`AccountManagerService` 通过 `AccountAuthenticatorCache`（扩展自 `RegisteredServicesCache`）发现验证器：

```
Source: frameworks/base/services/core/java/com/android/server/accounts/AccountAuthenticatorCache.java
        frameworks/base/services/core/java/com/android/server/accounts/IAccountAuthenticatorCache.java
```

发现过程扫描声明了以下内容的服务：

```xml
<service android:name=".auth.AuthService"
         android:exported="true">
    <intent-filter>
        <action android:name="android.accounts.AccountAuthenticator" />
    </intent-filter>
    <meta-data
        android:name="android.accounts.AccountAuthenticator"
        android:resource="@xml/authenticator" />
</service>
```

当 `AccountManagerService` 需要与验证器交互时（例如获取令牌或添加账户），它会绑定到验证器服务，并通过 `IAccountAuthenticator` AIDL 接口进行通信：

```mermaid
sequenceDiagram
    participant AMS as AccountManagerService
    participant AAC as AccountAuthenticatorCache
    participant SM as ServiceManager
    participant AUTH as Authenticator Service
    participant AAB as AbstractAccountAuthenticator

    AMS->>AAC: getServiceInfo(accountType)
    AAC-->>AMS: ComponentName of authenticator
    AMS->>SM: bindService(componentName, BIND_AUTO_CREATE)
    SM-->>AUTH: Start service
    AUTH->>AAB: onBind() returns getIBinder()
    AUTH-->>AMS: IAccountAuthenticator binder
    AMS->>AAB: getAuthToken(response, account, tokenType, options)
    AAB->>AAB: Validate credentials, contact server
    AAB-->>AMS: Bundle with KEY_AUTHTOKEN
    AMS->>AMS: Cache token in TokenCache + AccountsDb
```

### 32.2.7 CryptoHelper——安全会话存储

`CryptoHelper` 由 `AccountManagerService` 用于加密和解密基于会话的账户添加流程中的会话包：

```
Source: frameworks/base/services/core/java/com/android/server/accounts/CryptoHelper.java
```

它使用存储在 Android KeyStore 中的每设备密钥来保护可能在账户迁移期间跨设备传输的会话数据。

### 32.2.8 AccountManagerService Shell 命令

`AccountManagerService` 支持用于调试的 Shell 命令：

```
Source: frameworks/base/services/core/java/com/android/server/accounts/AccountManagerServiceShellCommand.java
```

Shell 命令接口很窄：`onCommand()` 只处理 `get-bind-instant-service-allowed` 和 `set-bind-instant-service-allowed`（以及 `help`）。没有用于列出账户的子命令；请使用 `dumpsys account` 来实现该功能。

```bash
# Read/write the instant-app bind policy for a user
adb shell cmd account get-bind-instant-service-allowed --user 0
adb shell cmd account set-bind-instant-service-allowed --user 0 true

# Dump account service state (shows accounts per user)
adb shell dumpsys account
```

### 32.2.9 基于会话的账户添加

Android 7.0 引入了基于会话的账户添加以提高安全性。验证器可以使用两阶段流程，而不是直接创建账户：

```mermaid
sequenceDiagram
    participant App as Application
    participant AMS as AccountManagerService
    participant AUTH as Authenticator

    App->>AMS: startAddAccountSession(type, ...)
    AMS->>AUTH: startAddAccountSession(response, type, features, options)
    AUTH-->>AMS: Bundle with encrypted session data
    AMS-->>App: Session Bundle

    Note over App: App can transfer session to another device/context

    App->>AMS: finishSession(sessionBundle, ...)
    AMS->>AUTH: finishSession(response, sessionBundle)
    AUTH->>AUTH: Decrypt session, create account
    AUTH-->>AMS: Bundle with account name + type
    AMS->>AMS: addAccountExplicitly()
    AMS-->>App: Account created
```

### 32.2.10 权限模型

AccountManagerService 实施分层权限模型：

| 操作 | 所需权限/条件 |
|-----------|-------------------------------|
| `getAccounts()` | 调用者对账户可见（可见性检查） |
| `getAccountsByType(type)` | 调用者对该类型的账户可见 |
| `addAccountExplicitly()` | 与验证器相同的签名，或 `ACCOUNT_MANAGER` 权限 |
| `removeAccount()` | `ACCOUNT_MANAGER` 权限，或账户所有者 |
| `getAuthToken()` | 用户同意授权，或同一验证器 |
| `getPassword()` | 与验证器相同的 UID |
| `setPassword()` | 与验证器相同的 UID |
| 跨用户操作 | `INTERACT_ACROSS_USERS_FULL` |

`ACCOUNT_MANAGER` 权限（`android.permission.ACCOUNT_MANAGER`）是一种签名级权限，仅由系统持有。

---
## 32.3 账户认证（Account Authentication）

### 32.3.1 AbstractAccountAuthenticator（抽象账户认证器）

`AbstractAccountAuthenticator` 是第三方认证器必须扩展的基类。它定义了系统与认证逻辑之间的契约：

```
Source: frameworks/base/core/java/android/accounts/AbstractAccountAuthenticator.java
```

该类使用了**传输（Transport）**模式——它包含一个内部类 `Transport`，该类扩展了 `IAccountAuthenticator.Stub`，并将调用委托给抽象方法，同时添加了错误处理和日志记录：

```java
// Simplified from AbstractAccountAuthenticator.java
public abstract class AbstractAccountAuthenticator {

    private class Transport extends IAccountAuthenticator.Stub {
        @Override
        public void getAuthToken(IAccountAuthenticatorResponse response,
                Account account, String authTokenType, Bundle options) {
            // Delegates to the abstract method, catches exceptions,
            // and sends results back through the response
            Bundle result = AbstractAccountAuthenticator.this
                .getAuthToken(new AccountAuthenticatorResponse(response),
                    account, authTokenType, options);
            if (result != null) {
                response.onResult(result);
            }
        }
    }

    // Abstract methods that authenticators must implement:
    public abstract Bundle addAccount(...);
    public abstract Bundle getAuthToken(...);
    public abstract String getAuthTokenLabel(String authTokenType);
    public abstract Bundle confirmCredentials(...);
    public abstract Bundle updateCredentials(...);
    public abstract Bundle hasFeatures(...);
    public abstract Bundle editProperties(...);
}
```

### 32.3.2 认证令牌流程（Auth Token Flow）

认证令牌获取流程是最常见的认证器交互场景：

```mermaid
sequenceDiagram
    participant App as Application
    participant AM as AccountManager
    participant AMS as AccountManagerService
    participant TC as TokenCache
    participant DB as AccountsDb
    participant AUTH as Authenticator

    App->>AM: getAuthToken(account, tokenType, options, activity, callback)

    AM->>AMS: getAuthToken(response, account, tokenType, ...)
    AMS->>TC: get(account, tokenType, callerPkg, sigDigest)

    alt Token in cache and not expired
        TC-->>AMS: cached token
        AMS-->>AM: Bundle(KEY_AUTHTOKEN = token)
        AM-->>App: callback.run(future)
    else Token not cached
        AMS->>DB: findAuthTokenByAccount(account, tokenType)
        alt Token in database
            DB-->>AMS: stored token
            AMS->>TC: put(key, token, expiry)
            AMS-->>AM: Bundle(KEY_AUTHTOKEN = token)
        else No stored token
            AMS->>AUTH: getAuthToken(response, account, tokenType, options)
            alt Authenticator returns token directly
                AUTH-->>AMS: Bundle(KEY_AUTHTOKEN = newToken)
                AMS->>DB: insertAuthToken(account, tokenType, newToken)
                AMS->>TC: put(key, newToken, expiry)
                AMS-->>AM: Bundle(KEY_AUTHTOKEN = newToken)
            else Authenticator requires user interaction
                AUTH-->>AMS: Bundle(KEY_INTENT = loginIntent)
                AMS-->>AM: Bundle(KEY_INTENT = loginIntent)
                AM->>AM: Launch loginIntent via Activity
                Note over AM: User enters credentials
                AM-->>App: callback.run(future) with token
            end
        end
    end
```

### 32.3.3 令牌失效（Token Invalidation）

当服务器拒绝缓存的令牌时，应用程序必须使其失效：

```java
// Application discovers token is invalid
accountManager.invalidateAuthToken(accountType, staleToken);

// Then request a new one
AccountManagerFuture<Bundle> future = accountManager.getAuthToken(
    account, tokenType, options, activity, callback, handler);
```

在内部，`invalidateAuthToken` 会从以下位置移除令牌：

1. 内存中的 `TokenCache`
2. `AccountsDb` 中的 `authtokens` 表

这将强制下一次 `getAuthToken` 调用联系认证器以获取新令牌。

### 32.3.4 令牌过期（Token Expiry）

认证器可以使用 `AbstractAccountAuthenticator.KEY_CUSTOM_TOKEN_EXPIRY` bundle 键设置令牌过期时间：

```java
// In your authenticator's getAuthToken():
Bundle result = new Bundle();
result.putString(AccountManager.KEY_AUTHTOKEN, token);
result.putString(AccountManager.KEY_ACCOUNT_NAME, account.name);
result.putString(AccountManager.KEY_ACCOUNT_TYPE, account.type);
// Token expires in 1 hour
result.putLong(AbstractAccountAuthenticator.KEY_CUSTOM_TOKEN_EXPIRY,
    System.currentTimeMillis() + 3600_000L);
return result;
```

`TokenCache` 在返回缓存的令牌之前会检查过期时间：

```java
// Simplified from TokenCache logic in AccountManagerService
TokenCache.Value tokenValue = accounts.tokenCache.get(cacheKey);
if (tokenValue != null) {
    if (tokenValue.expiryEpochMillis > System.currentTimeMillis()) {
        return tokenValue.token;  // Valid cached token
    } else {
        accounts.tokenCache.remove(cacheKey);  // Expired
    }
}
```

### 32.3.5 实现一个认证器（Implementing an Authenticator）

一个完整的认证器需要三个组件：

**1. 认证器类（Authenticator class）：**

```java
public class MyAuthenticator extends AbstractAccountAuthenticator {

    public MyAuthenticator(Context context) {
        super(context);
    }

    @Override
    public Bundle addAccount(AccountAuthenticatorResponse response,
            String accountType, String authTokenType,
            String[] requiredFeatures, Bundle options) {
        // Return an Intent to launch the login UI
        Intent intent = new Intent(context, LoginActivity.class);
        intent.putExtra(AccountManager.KEY_ACCOUNT_AUTHENTICATOR_RESPONSE,
            response);
        Bundle bundle = new Bundle();
        bundle.putParcelable(AccountManager.KEY_INTENT, intent);
        return bundle;
    }

    @Override
    public Bundle getAuthToken(AccountAuthenticatorResponse response,
            Account account, String authTokenType, Bundle options) {
        // Try to get cached password
        AccountManager am = AccountManager.get(context);
        String password = am.getPassword(account);

        if (password != null) {
            // Exchange credentials for token with server
            String token = myServerApi.authenticate(account.name, password);
            if (token != null) {
                Bundle result = new Bundle();
                result.putString(AccountManager.KEY_ACCOUNT_NAME, account.name);
                result.putString(AccountManager.KEY_ACCOUNT_TYPE, account.type);
                result.putString(AccountManager.KEY_AUTHTOKEN, token);
                return result;
            }
        }

        // Credentials invalid -- prompt user
        Intent intent = new Intent(context, LoginActivity.class);
        intent.putExtra(AccountManager.KEY_ACCOUNT_AUTHENTICATOR_RESPONSE,
            response);
        Bundle bundle = new Bundle();
        bundle.putParcelable(AccountManager.KEY_INTENT, intent);
        return bundle;
    }

    @Override
    public Bundle hasFeatures(AccountAuthenticatorResponse response,
            Account account, String[] features) {
        Bundle result = new Bundle();
        result.putBoolean(AccountManager.KEY_BOOLEAN_RESULT, true);
        return result;
    }

    // ... other abstract methods ...
}
```

**2. 服务（Service）：**

```java
public class AuthenticatorService extends Service {
    private MyAuthenticator authenticator;

    @Override
    public void onCreate() {
        authenticator = new MyAuthenticator(this);
    }

    @Override
    public IBinder onBind(Intent intent) {
        return authenticator.getIBinder();
    }
}
```

**3. XML 元数据（`res/xml/authenticator.xml`）：**

```xml
<account-authenticator
    xmlns:android="http://schemas.android.com/apk/res/android"
    android:accountType="com.example.myapp"
    android:icon="@drawable/ic_account"
    android:smallIcon="@drawable/ic_account_small"
    android:label="@string/account_label"
    android:accountPreferences="@xml/account_preferences" />
```

### 32.3.6 AccountAuthenticatorActivity（账户认证器 Activity）

`AccountAuthenticatorActivity` 是一个基类，用于处理认证器 UI 流程（登录界面、凭据输入）的 Activity：

```
Source: frameworks/base/core/java/android/accounts/AccountAuthenticatorActivity.java
```

该类在框架中被标记为 `@Deprecated`：Javadoc 建议应用程序直接继承 `Activity`，因为该基类与 AppCompat 不兼容，并且其所提供的行为（暂存 `AccountAuthenticatorResponse` 并以结果结束）足够小，可以手动实现。以下模式仍然具有指导意义，但新的认证器通常将响应直接接入普通的 `Activity`。

```java
public class LoginActivity extends AccountAuthenticatorActivity {

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        setContentView(R.layout.activity_login);

        // The response is passed via the intent
        AccountAuthenticatorResponse response = getIntent()
            .getParcelableExtra(AccountManager.KEY_ACCOUNT_AUTHENTICATOR_RESPONSE);
    }

    private void onLoginSuccess(String accountName, String token) {
        AccountManager am = AccountManager.get(this);

        // Create the account
        Account account = new Account(accountName, "com.example.myapp");
        am.addAccountExplicitly(account, null, null);
        am.setAuthToken(account, "full_access", token);

        // Return result to AccountManagerService
        Bundle result = new Bundle();
        result.putString(AccountManager.KEY_ACCOUNT_NAME, accountName);
        result.putString(AccountManager.KEY_ACCOUNT_TYPE, "com.example.myapp");
        setAccountAuthenticatorResult(result);
        finish();
    }
}
```

关键的调用是 `setAccountAuthenticatorResult()`——它通过传递给 Activity 的 `AccountAuthenticatorResponse` 将结果发送回 `AccountManagerService`。如果没有这个调用，调用应用程序中的 `AccountManagerFuture` 将永远不会完成。

### 32.3.7 跨配置文件账户共享（Cross-Profile Account Sharing）

在托管配置文件（工作配置文件）场景中，账户可以在个人配置文件和工作配置文件之间共享：

```mermaid
graph TD
    subgraph "Personal Profile (User 0)"
        PA["Personal Account<br/>user@company.com"]
    end

    subgraph "Work Profile (User 10)"
        WA["Shared Account<br/>user@company.com (copy)"]
    end

    subgraph AccountManagerService
        AMS[accountCloneToProfile / accountMovedToProfile]
    end

    PA -->|DPC copies account| AMS
    AMS -->|Creates shadow account| WA
```

设备策略控制器（Device Policy Controller, DPC）可以通过 `AccountManager.copyAccountToUser()`（系统使用的隐藏 API）触发账户迁移。`AccountManagerService` 使用 DE 数据库中的 `shared_accounts` 表处理跨配置文件账户复制。

### 32.3.8 认证流程示意图（Authentication Flow Diagram）

```mermaid
graph TD
    A[App calls addAccount] --> B{"Authenticator<br/>has credentials?"}
    B -->|Yes| C["Create Account directly<br/>Return Bundle with<br/>KEY_ACCOUNT_NAME"]
    B -->|No| D["Return Bundle with<br/>KEY_INTENT → LoginActivity"]
    D --> E[User enters credentials]
    E --> F{Credentials valid?}
    F -->|Yes| G["LoginActivity calls<br/>addAccountExplicitly"]
    G --> H["Set auth token<br/>response.onResult"]
    F -->|No| I["Show error,<br/>retry"]
    I --> E
    C --> J["AccountManagerService<br/>stores account in DB"]
    H --> J
    J --> K["Broadcast<br/>LOGIN_ACCOUNTS_CHANGED"]
```

---
## 32.4 同步管理器（SyncManager）

### 32.4.1 同步管理器的架构

`SyncManager` 负责调度和执行后台数据同步。它本身不执行同步操作，而是协调完成实际工作的**同步适配器**。

```
Source: frameworks/base/services/core/java/com/android/server/content/SyncManager.java
```

代码注释中体现的关键设计原则：

> 所有已调度的同步都将作为作业传递给 JobScheduler。
> 每个周期性同步被调度为一个周期性作业。如果某个周期性同步失败，我们会创建一个新的单次 SyncOperation，并将其 sourcePeriodicId 字段设置为该周期性同步的 jobId。

```mermaid
graph TD
    subgraph "Application Layer"
        CR[ContentResolver]
        APP[Application Code]
    end

    subgraph "system_server"
        CS["ContentService<br/>IContentService.Stub"]
        SM[SyncManager]
        SSE["SyncStorageEngine<br/>Sync state persistence"]
        SMC["SyncManagerConstants<br/>Retry/backoff config"]
    end

    subgraph "JobScheduler"
        JS[JobScheduler]
        SJS["SyncJobService<br/>JobService"]
    end

    subgraph "Sync Adapter Process"
        SA["AbstractThreadedSyncAdapter<br/>ISyncAdapter.Stub"]
    end

    APP --> CR
    CR -->|requestSync| CS
    CS --> SM
    SM --> SSE
    SM -->|schedule| JS
    JS -->|onStartJob| SJS
    SJS --> SM
    SM -->|bind + startSync| SA
    SA -->|ContentProvider operations| CR
    SA -->|SyncResult| SM
    SM -->|update state| SSE
```

### 32.4.2 同步管理器的初始化

同步管理器在系统服务器启动时进行初始化，并设置若干子系统：

```mermaid
sequenceDiagram
    participant SS as SystemServer
    participant CS as ContentService
    participant SM as SyncManager
    participant SSE as SyncStorageEngine
    participant JS as JobScheduler
    participant SAC as SyncAdaptersCache

    SS->>CS: Start ContentService
    CS->>SM: new SyncManager(context)
    SM->>SSE: SyncStorageEngine.init(context)
    SSE->>SSE: Read sync state from disk
    SM->>SAC: new SyncAdaptersCache(context)
    SAC->>SAC: Scan for registered sync adapters
    SM->>SM: Register BroadcastReceiver for:
    Note over SM: BOOT_COMPLETED, connectivity,<br/>account changes, package changes
    SM->>JS: Connect to JobScheduler
    SM->>SM: Schedule initial sync check
```

### 32.4.3 SyncOperation —— 同步单元

每个同步请求都由一个 `SyncOperation` 表示：

```
Source: frameworks/base/services/core/java/com/android/server/content/SyncOperation.java
```

```java
// Key fields from SyncOperation.java
public class SyncOperation {
    public final SyncStorageEngine.EndPoint target;  // account + authority + userId
    public final int owningUid;
    public final String owningPackage;
    public final int reason;          // Why this sync was triggered
    public final int syncSource;      // Where initiated (user, periodic, etc.)
    public final boolean allowParallelSyncs;
    public final boolean isPeriodic;
    public final int sourcePeriodicId;  // Parent periodic job ID
    public final String key;          // Deduplication key
    public final long periodMillis;   // Periodic interval
    public final long flexMillis;     // Periodic flex window
    private volatile Bundle mImmutableExtras;  // Sync extras
}
```

同步原因定义为常量：

| 原因常量 | 值 | 描述 |
|-----------------|-------|-------------|
| `REASON_BACKGROUND_DATA_SETTINGS_CHANGED` | -1 | 数据设置更改 |
| `REASON_ACCOUNTS_UPDATED` | -2 | 添加/移除账户 |
| `REASON_SERVICE_CHANGED` | -3 | 注册/取消注册同步适配器 |
| `REASON_PERIODIC` | -4 | 周期性同步定时器触发 |
| `REASON_IS_SYNCABLE` | -5 | 权限变为可同步 |
| `REASON_SYNC_AUTO` | -6 | 启用自动同步 |
| `REASON_MASTER_SYNC_AUTO` | -7 | 启用全局自动同步 |
| `REASON_USER_START` | -8 | 用户手动触发同步 |

### 32.4.4 通过 JobScheduler 调度同步

同步管理器将所有的调度委托给 `JobScheduler`。每个 `SyncOperation` 被转换为一个 `JobInfo`：

```mermaid
sequenceDiagram
    participant SM as SyncManager
    participant SO as SyncOperation
    participant JS as JobScheduler

    SM->>SO: Create SyncOperation
    SM->>SM: scheduleSyncOperationH(op, delay)
    SM->>SM: Convert to JobInfo:
    Note over SM: jobId = unique per operation<br/>setExtras(op.toJobExtras())<br/>setRequiredNetworkType(CONNECTED)<br/>setBackoffCriteria(initialBackoff, LINEAR)<br/>setPeriodic(periodMs, flexMs) [if periodic]<br/>setDeadline(deadline) [if expedited]
    SM->>JS: schedule(jobInfo)
    JS-->>SM: JobScheduler.RESULT_SUCCESS

    Note over JS: When constraints met...
    JS->>SJS: onStartJob(params)
    SJS->>SM: Dispatch sync execution
```

`SyncJobService` 是 JobScheduler 与 SyncManager 之间的桥梁：

```
Source: frameworks/base/services/core/java/com/android/server/content/SyncJobService.java
```

```java
// From SyncJobService.java
public class SyncJobService extends JobService {
    @Override
    public boolean onStartJob(JobParameters params) {
        SyncOperation op = SyncOperation.maybeCreateFromJobExtras(params.getExtras());
        // ... dispatch to SyncManager for execution
        return true;  // Work is ongoing
    }

    @Override
    public boolean onStopJob(JobParameters params) {
        // Cancel the running sync
        return false;  // Don't reschedule
    }
}
```

### 32.4.5 同步执行

当某个同步作业触发时，同步管理器绑定到相应的同步适配器服务并执行同步：

```mermaid
sequenceDiagram
    participant SM as SyncManager
    participant CONN as ServiceConnection
    participant SA as SyncAdapter Service
    participant ATSA as AbstractThreadedSyncAdapter
    participant CP as ContentProvider

    SM->>CONN: bindService(syncAdapterIntent, BIND_AUTO_CREATE)
    CONN-->>SM: onServiceConnected(ISyncAdapter binder)
    SM->>SA: startSync(syncContext, authority, account, extras)
    SA->>ATSA: onPerformSync(account, extras, authority, provider, syncResult)
    ATSA->>CP: ContentProvider.query/insert/update/delete
    CP-->>ATSA: Data
    ATSA->>ATSA: Process data, update local storage
    ATSA-->>SM: SyncResult (stats, errors)

    alt Sync succeeded
        SM->>SM: clearBackoff(authority)
        SM->>SM: rescheduleAllSyncs()
    else Sync failed (soft error)
        SM->>SM: increaseBackoff(authority)
        SM->>SM: scheduleRetry(op, backoffDelay)
    else Sync failed (hard error)
        SM->>SM: Log error, notify user
    end

    SM->>CONN: unbindService()
```

### 32.4.6 同步适配器的发现

同步管理器通过 `SyncAdaptersCache` 发现已注册的同步适配器，该类继承自 `RegisteredServicesCache`：

```
Source: frameworks/base/core/java/android/content/SyncAdaptersCache.java
```

通过扫描声明以下内容的服务来发现同步适配器：

```xml
<intent-filter>
    <action android:name="android.content.SyncAdapter" />
</intent-filter>
<meta-data
    android:name="android.content.SyncAdapter"
    android:resource="@xml/syncadapter" />
```

同步适配器的 XML 资源声明如下属性：

| 属性 | 用途 |
|-----------|---------|
| `contentAuthority` | 要同步的 ContentProvider 权限 |
| `accountType` | 账户类型（必须与认证器匹配） |
| `userVisible` | 此适配器是否在设置中显示 |
| `supportsUploading` | 是否处理仅上传的同步 |
| `allowParallelSyncs` | 是否允许多个实例同时运行 |
| `isAlwaysSyncable` | 默认是否启用同步 |
| `settingsActivity` | 同步适配器设置的 Activity |

```mermaid
graph TD
    subgraph PM_GROUP["Package Manager"]
        PM["PackageManager<br/>Intent scan"]
    end

    subgraph SyncAdaptersCache
        SAC[RegisteredServicesCache]
        SA1["SyncAdapterType<br/>com.google / contacts"]
        SA2["SyncAdapterType<br/>com.google / calendar"]
        SA3["SyncAdapterType<br/>com.example / provider"]
    end

    subgraph SyncManager
        SM["SyncManager<br/>Uses cache for scheduling"]
    end

    PM -->|scan for android.content.SyncAdapter| SAC
    SAC --> SA1
    SAC --> SA2
    SAC --> SA3
    SAC --> SM
```

### 32.4.7 同步冲突解决

当多个同步操作针对同一权限和账户时，同步管理器应用去重逻辑：

```java
// From SyncManager.java -- simplified scheduling logic
void scheduleSyncOperationH(SyncOperation op, long delay) {
    // Check for existing identical operation
    SyncOperation existingOp = findExistingOp(op.key);
    if (existingOp != null) {
        // Keep the one with earlier expected run time
        if (existingOp.expectedRuntime <= op.expectedRuntime) {
            return;  // Existing op wins
        }
        // Cancel existing, schedule new
        cancelJob(existingOp);
    }
    // Assign job ID and schedule with JobScheduler
    op.jobId = nextJobId();
    scheduleJob(op, delay);
}
```

去重键由以下要素构成：

- 账户名称与类型
- 内容权限
- 同步附加参数（Bundle 内容）
- 是周期性同步还是单次同步

### 32.4.8 应用待机与同步节流

从 Android 6.0 开始，应用待机会影响同步调度。处于待机桶中的应用将获得降低的同步频率：

```
Source: frameworks/base/services/core/java/com/android/server/content/SyncManager.java
```

| 待机桶 | 同步行为 |
|----------------|---------------|
| 活跃（Active） | 正常同步频率 |
| 工作集（Working Set） | 正常同步频率 |
| 频繁（Frequent） | 降低的频率 |
| 稀少（Rare） | 严重节流，可能延迟数小时 |
| 受限（Restricted） | 同步可能被完全阻止 |
| 豁免（Exempted） | 不受待机影响（系统应用） |

同步管理器在调度前会检查应用的待机桶：

```java
// From SyncManager constants
private static final int DEF_MAX_RETRIES_WITH_APP_STANDBY_EXEMPTION = 5;
```

在 5 次重试失败后，同步适配器将失去其应用待机豁免权，并受正常的待机节流限制。

### 32.4.9 退避与重试

同步管理器对失败的同步采用指数退避策略：

```
Source: frameworks/base/services/core/java/com/android/server/content/SyncManagerConstants.java
```

| 参数 | 默认值 | 描述 |
|-----------|---------|-------------|
| `initial_sync_retry_time_in_seconds` | 30 | 首次重试延迟 |
| `retry_time_increase_factor` | 2.0 | 指数因子 |
| `max_sync_retry_time_in_seconds` | 3600（1 小时） | 最大退避时间 |
| `max_retries_with_app_standby_exemption` | 5 | 在待机节流前的重试次数 |

失败同步的退避序列：30 秒、60 秒、120 秒、240 秒、480 秒……，直至 3600 秒。

### 32.4.10 同步监控

同步管理器会监控正在运行的同步进度。如果同步适配器看起来挂起（无网络流量），则可能被取消：

```java
// From SyncManager.java
private static final long SYNC_MONITOR_WINDOW_LENGTH_MILLIS = 60 * 1000; // 60 seconds
private static final int SYNC_MONITOR_PROGRESS_THRESHOLD_BYTES = 10;    // 10 bytes
```

每 60 秒，同步管理器会检查同步适配器是否已传输至少 10 字节（发送 + 接收）。如果没有，则认为同步已停滞。

### 32.4.11 同步唤醒锁

同步管理器在同步执行期间会获取唤醒锁，以防止设备在同步过程中休眠：

```java
// From SyncManager.java
private static final String SYNC_WAKE_LOCK_PREFIX = "*sync*/";
private static final String HANDLE_SYNC_ALARM_WAKE_LOCK = "SyncManagerHandleSyncAlarm";
private static final String SYNC_LOOP_WAKE_LOCK = "SyncLoopWakeLock";
```

每个正在运行的同步都拥有其专属的命名唤醒锁（`*sync*/authority`），该锁会出现在 `dumpsys power` 输出和电池统计中。这允许电池分析将功耗归因到特定的同步适配器。

### 32.4.12 同步日志记录

`SyncLogger` 提供详细的操作日志，可通过 `dumpsys content` 检索：

```
Source: frameworks/base/services/core/java/com/android/server/content/SyncLogger.java
```

日志记录的内容包括：

- 同步调度决策（为何要调度或跳过同步）
- 同步执行的开始/结束时间
- 同步结果与统计信息
- 退避变化
- 账户与适配器状态变化

### 32.4.13 SyncStorageEngine —— 持久化状态

`SyncStorageEngine` 将同步配置和历史记录持久化到磁盘：

```
Source: frameworks/base/services/core/java/com/android/server/content/SyncStorageEngine.java
```

它存储以下内容：

| 数据 | 持久化方式 | 描述 |
|------|-------------|-------------|
| 权限信息 | XML 文件 | 每个权限的同步设置（可同步、退避、延迟） |
| 同步状态 | Proto 文件 | 同步历史（上次成功、上次失败、统计信息） |
| 待处理操作 | Proto 文件 | 等待执行的操作 |
| 主同步自动 | XML 属性 | 全局自动同步开关 |
| 每权限自动同步 | XML 属性 | 每个账户/权限的自动同步开关 |

`EndPoint` 类用于标识同步目标：

```java
// From SyncStorageEngine.java
public static class EndPoint {
    public final Account account;
    public final String provider;   // Content authority
    public final int userId;
}

public static class AuthorityInfo {
    public final EndPoint target;
    public final int ident;         // Unique authority ID
    public boolean enabled;         // Auto-sync enabled
    public int syncable;            // -1 unknown, 0 not syncable, 1 syncable
    public long backoffTime;
    public long backoffDelay;
    public long delayUntil;
}
```

---
## 32.5 ContentResolver Sync

### 32.5.1 ContentResolver Sync API

应用程序通常通过 `ContentResolver` 静态方法与同步框架交互，而不是直接使用 `SyncManager`：

```java
// Request an immediate sync
Bundle extras = new Bundle();
extras.putBoolean(ContentResolver.SYNC_EXTRAS_MANUAL, true);
extras.putBoolean(ContentResolver.SYNC_EXTRAS_EXPEDITED, true);
ContentResolver.requestSync(account, authority, extras);

// Using SyncRequest.Builder (modern API)
SyncRequest request = new SyncRequest.Builder()
    .setSyncAdapter(account, authority)
    .setManual(true)
    .setExpedited(true)
    .build();
ContentResolver.requestSync(request);
```

### 32.5.2 Sync Extras

Sync extras 是控制同步行为的 Bundle 键：

| Extra Key | 类型 | 描述 |
|-----------|------|------|
| `SYNC_EXTRAS_MANUAL` | boolean | 用户发起的同步（绕过退避） |
| `SYNC_EXTRAS_EXPEDITED` | boolean | 请求立即执行 |
| `SYNC_EXTRAS_UPLOAD` | boolean | 仅上传本地更改 |
| `SYNC_EXTRAS_FORCE` | boolean | 已弃用；使用 MANUAL |
| `SYNC_EXTRAS_IGNORE_SETTINGS` | boolean | 忽略自动同步设置 |
| `SYNC_EXTRAS_IGNORE_BACKOFF` | boolean | 忽略退避延迟 |
| `SYNC_EXTRAS_DO_NOT_RETRY` | boolean | 失败时不重试 |
| `SYNC_EXTRAS_INITIALIZE` | boolean | 首次初始化同步 |
| `SYNC_EXTRAS_REQUIRE_CHARGING` | boolean | 仅在充电时同步 |
| `SYNC_EXTRAS_SCHEDULE_AS_EXPEDITED_JOB` | boolean | 通过加急任务安排 |

### 32.5.3 Periodic Sync（周期性同步）

应用程序可以安排周期性后台同步：

```java
// Add a periodic sync every 60 minutes with 10 minute flex
ContentResolver.addPeriodicSync(
    account,
    "com.example.provider",     // authority
    Bundle.EMPTY,               // extras
    60 * 60                     // poll frequency in seconds
);

// Using SyncRequest.Builder with flex time
SyncRequest request = new SyncRequest.Builder()
    .syncPeriodic(60 * 60, 10 * 60)  // period, flex (seconds)
    .setSyncAdapter(account, authority)
    .build();
ContentResolver.requestSync(request);

// Remove a periodic sync
ContentResolver.removePeriodicSync(account, authority, Bundle.EMPTY);
```

灵活时间允许系统批次处理来自不同应用的周期性同步，从而减少电池影响。同步会在窗口 `[scheduledTime - flexTime, scheduledTime]` 内执行。

### 32.5.4 Auto-Sync Control（自动同步控制）

自动同步有两个控制层级：

```java
// Global auto-sync master toggle
ContentResolver.setMasterSyncAutomatically(true);
boolean masterEnabled = ContentResolver.getMasterSyncAutomatically();

// Per-account/authority auto-sync
ContentResolver.setSyncAutomatically(account, authority, true);
boolean autoSync = ContentResolver.getSyncAutomatically(account, authority);
```

除非主开关 AND 按权限开关均已启用，否则同步框架不会执行周期性同步或更改触发的同步。

### 32.5.5 Sync Status Observation（同步状态观察）

应用程序可以观察同步状态：

```java
// Check if any sync is currently active
boolean syncing = ContentResolver.isSyncActive(account, authority);

// Check if a sync is pending
boolean pending = ContentResolver.isSyncPending(account, authority);

// Get sync status
SyncStatusInfo status = ContentResolver.getSyncStatus(account, authority);
if (status != null) {
    long lastSuccess = status.lastSuccessTime;
    long lastFailure = status.lastFailureTime;
    int numSyncs = status.numSyncs;
    String lastFailureMesg = status.lastFailureMesg;
}

// Register for sync status changes
Object handle = ContentResolver.addStatusChangeListener(
    ContentResolver.SYNC_OBSERVER_TYPE_ACTIVE
        | ContentResolver.SYNC_OBSERVER_TYPE_PENDING
        | ContentResolver.SYNC_OBSERVER_TYPE_SETTINGS,
    new SyncStatusObserver() {
        @Override
        public void onStatusChanged(int which) {
            // Sync state changed, update UI
        }
    }
);

// Don't forget to unregister
ContentResolver.removeStatusChangeListener(handle);
```

### 32.5.6 Change-Triggered Sync（更改触发的同步）

ContentResolver 支持通过 `ContentObserver` 集成在数据更改时触发同步：

```java
// When local data changes, notify the sync framework
ContentResolver resolver = context.getContentResolver();
resolver.notifyChange(MyContract.CONTENT_URI, null, true);
// The third parameter (syncToNetwork) = true triggers a sync

// Alternatively, register a ContentObserver in SyncManager
// SyncManager automatically observes authorities for registered adapters
```

当以 `syncToNetwork = true` 调用 `notifyChange()` 时，`ContentService` 会将通知转发给 `SyncManager`，后者会为所有注册到该权限的适配器安排同步。同步会延迟 `LOCAL_SYNC_DELAY`（默认 30 秒），以批次处理连续的快速更改。

```mermaid
sequenceDiagram
    participant App as Application
    participant CR as ContentResolver
    participant CS as ContentService
    participant SM as SyncManager

    App->>CR: insert(uri, values)
    App->>CR: notifyChange(uri, null, syncToNetwork=true)
    CR->>CS: notifyChange(uri, observer, syncToNetwork=true)
    CS->>SM: scheduleLocalSync(authority)
    SM->>SM: Delay by LOCAL_SYNC_DELAY (30s)
    SM->>SM: scheduleSyncOperationH(op, 30000)
    Note over SM: After delay, JobScheduler fires the sync
```

### 32.5.7 Sync Exemption Levels（同步豁免级别）

同步框架使用豁免级别来确定优先级：

| Exemption Level | 值 | 描述 | 效果 |
|----------------|----|------|------|
| `SYNC_EXEMPTION_NONE` | 0 | 正常同步 | 受所有限制 |
| `SYNC_EXEMPTION_PROMOTE_BUCKET` | 1 | 临时提升存储桶 | 将应用移至更高的待机存储桶（在 `dumpsys content` 中显示为 `STANDBY-EXEMPTED`） |
| `SYNC_EXEMPTION_PROMOTE_BUCKET_WITH_TEMP` | 2 | 提升 + 临时允许列表 | 同时授予临时电源允许列表 / FGS 启动（显示为 `STANDBY-EXEMPTED(TOP)`） |

```
Source: frameworks/base/core/java/android/content/ContentResolver.java
        frameworks/base/services/core/java/com/android/server/content/SyncManager.md
```

这些常量位于 `ContentResolver` 中（`SYNC_EXEMPTION_NONE`、`SYNC_EXEMPTION_PROMOTE_BUCKET`、`SYNC_EXEMPTION_PROMOTE_BUCKET_WITH_TEMP`）。豁免由 `ContentService` 按调用方计算（参见 `getSyncExemptionAndCleanUpExtrasForCaller()`），这样由前台应用代表后台同步适配器请求的同步就不会被应用待机限制。`SyncManager.md` 设计说明详细描述了这两个级别。

### 32.5.8 ContentResolver 到 SyncManager 的流程

```mermaid
sequenceDiagram
    participant App as Application
    participant CR as ContentResolver
    participant CS as ContentService (Binder)
    participant SM as SyncManager
    participant SSE as SyncStorageEngine
    participant JS as JobScheduler

    App->>CR: requestSync(account, authority, extras)
    CR->>CS: requestSync(request)
    CS->>SM: scheduleSync(account, userId, reason, authority, extras, ...)
    SM->>SM: verifyJobScheduler() — ensure connection
    SM->>SM: computeSyncable(account, authority)

    alt Account is syncable
        SM->>SSE: getOrCreateAuthority(account, authority)
        SM->>SM: postScheduleSyncMessage()
        SM->>SM: scheduleSyncOperationH(new SyncOperation(...))
        SM->>JS: schedule(jobInfo)
        JS-->>SM: RESULT_SUCCESS
    else Account not syncable or sync disabled
        SM->>SM: Log and skip
    end
```

### 32.5.9 ContentService —— Binder 入口点

`ContentService` 是接收应用同步请求的 Binder 服务。它实现了 `IContentService` 并委托给 `SyncManager`：

```
Source: frameworks/base/services/core/java/com/android/server/content/ContentService.java
```

```mermaid
graph TD
    subgraph APP_PROC["Application Process"]
        CR["ContentResolver<br/>Static methods"]
    end

    subgraph system_server
        CS["ContentService<br/>IContentService.Stub"]
        SM[SyncManager]
        SSE[SyncStorageEngine]
    end

    CR -->|requestSync| CS
    CR -->|addPeriodicSync| CS
    CR -->|setSyncAutomatically| CS
    CR -->|setMasterSyncAutomatically| CS
    CR -->|getSyncStatus| CS
    CR -->|isSyncActive| CS

    CS -->|sync operations| SM
    CS -->|settings operations| SSE
```

ContentService 还管理 `ContentObserver` 注册，但这些与同步框架是分开的（它们用于 UI 更新，而同步用于网络同步）。

### 32.5.10 Sync Configuration Matrix（同步配置矩阵）

是否执行同步取决于多个配置因素：

```mermaid
graph TD
    START[Sync Requested] --> CHECK_MASTER{"Master Sync<br/>Enabled?"}
    CHECK_MASTER -->|No| SKIP[Skip Sync]
    CHECK_MASTER -->|Yes| CHECK_AUTO{"Auto-Sync<br/>Enabled for<br/>this authority?"}
    CHECK_AUTO -->|No and not manual| SKIP
    CHECK_AUTO -->|Yes or manual| CHECK_SYNCABLE{"Authority<br/>syncable?"}
    CHECK_SYNCABLE -->|No| SKIP
    CHECK_SYNCABLE -->|Yes| CHECK_ACCOUNT{"Account<br/>still exists?"}
    CHECK_ACCOUNT -->|No| SKIP
    CHECK_ACCOUNT -->|Yes| CHECK_NETWORK{"Network<br/>available?"}
    CHECK_NETWORK -->|No| DEFER["Defer until<br/>network available"]
    CHECK_NETWORK -->|Yes| CHECK_BACKOFF{"In backoff<br/>period?"}
    CHECK_BACKOFF -->|Yes and not manual| DEFER2["Defer until<br/>backoff expires"]
    CHECK_BACKOFF -->|No or manual| EXECUTE[Execute Sync]
```

### 32.5.11 Implementing a Sync Adapter（实现同步适配器）

一个同步适配器需要三个组件：

**1. 同步适配器类：**

```java
public class MySyncAdapter extends AbstractThreadedSyncAdapter {

    public MySyncAdapter(Context context, boolean autoInitialize) {
        super(context, autoInitialize);
    }

    @Override
    public void onPerformSync(Account account, Bundle extras,
            String authority, ContentProviderClient provider,
            SyncResult syncResult) {

        try {
            // 1. Get auth token
            AccountManager am = AccountManager.get(getContext());
            String token = am.blockingGetAuthToken(account,
                "com.example.sync", true);

            // 2. Fetch remote changes
            List<Item> remoteItems = myApi.fetchChanges(token);

            // 3. Apply to local ContentProvider
            ContentResolver resolver = getContext().getContentResolver();
            for (Item item : remoteItems) {
                ContentValues values = item.toContentValues();
                resolver.insert(MyContract.CONTENT_URI, values);
            }

            // 4. Push local changes
            Cursor localChanges = provider.query(
                MyContract.DIRTY_CONTENT_URI, null, null, null, null);
            if (localChanges != null) {
                while (localChanges.moveToNext()) {
                    myApi.pushChange(token, cursorToItem(localChanges));
                }
                localChanges.close();
            }

        } catch (AuthenticatorException | OperationCanceledException e) {
            syncResult.stats.numAuthExceptions++;
        } catch (IOException e) {
            syncResult.stats.numIoExceptions++;
        }
    }
}
```

**2. Service：**

```java
public class SyncService extends Service {
    private static MySyncAdapter syncAdapter;
    private static final Object lock = new Object();

    @Override
    public void onCreate() {
        synchronized (lock) {
            if (syncAdapter == null) {
                syncAdapter = new MySyncAdapter(this, true);
            }
        }
    }

    @Override
    public IBinder onBind(Intent intent) {
        return syncAdapter.getSyncAdapterBinder();
    }
}
```

**3. XML 元数据**（`res/xml/syncadapter.xml`）：

```xml
<sync-adapter
    xmlns:android="http://schemas.android.com/apk/res/android"
    android:contentAuthority="com.example.provider"
    android:accountType="com.example.myapp"
    android:userVisible="true"
    android:supportsUploading="true"
    android:allowParallelSyncs="false"
    android:isAlwaysSyncable="true" />
```

**4. AndroidManifest.xml 声明：**

```xml
<service
    android:name=".sync.SyncService"
    android:exported="true">
    <intent-filter>
        <action android:name="android.content.SyncAdapter" />
    </intent-filter>
    <meta-data
        android:name="android.content.SyncAdapter"
        android:resource="@xml/syncadapter" />
</service>
```

### 32.5.12 SyncResult —— 传递结果

`SyncResult` 对象是同步适配器返回给 SyncManager 的通道：

```java
public final class SyncResult implements Parcelable {
    // Set true to trigger soft error retry with backoff
    public boolean tooManyRetries;
    public boolean tooManyDeletions;
    public boolean databaseError;
    public boolean fullSyncRequested;
    public boolean partialSyncUnavailable;
    public boolean moreRecordsToGet;

    // Delay before retry (seconds)
    public long delayUntil;

    // Statistics
    public final SyncStats stats;
}

public class SyncStats implements Parcelable {
    public long numAuthExceptions;    // Auth failures
    public long numIoExceptions;      // Network failures
    public long numParseExceptions;   // Data format errors
    public long numConflictDetectedExceptions;
    public long numInserts;
    public long numUpdates;
    public long numDeletes;
    public long numEntries;
    public long numSkippedEntries;
}
```

SyncManager 解释结果：

| 条件 | 操作 |
|------|------|
| `numAuthExceptions > 0` | 软错误 —— 退避后重试 |
| `numIoExceptions > 0` | 软错误 —— 退避后重试 |
| `tooManyDeletions` | 向用户显示通知，暂停同步 |
| `fullSyncRequested` | 安排一次完整同步（非增量） |
| `delayUntil > 0` | 将下次同步延迟指定时间 |
| 无错误 | 清除退避，更新最后一次成功时间 |

---
## 32.6 Android 17 中的账户与同步（Account and Sync）

账户与同步框架是平台中最古老的子系统之一，因此其公开 API 表面在不同版本之间几乎没有变化。不过，Android 17 重新设计了 `AccountManagerService` 内部的存储路径，并加强了跨越 `SyncManager` 边界的数据安全性。以下更改全部纳入 17 开发分支，且未附带任何新的面向应用的 API，但它们改变了系统存储凭据的方式以及系统对恶意同步请求的容忍度。

### 32.6.1 解耦 CE 和 DE 账户数据库

过去，凭据加密（CE）数据库和设备加密（DE）数据库被视为一个逻辑存储单元：CE 数据库通过 SQLite 的 `ATTACH DATABASE` 附加到 DE 数据库上打开，同时涉及两个数据库的写入操作都在一个以 DE 为根的事务中执行。Android 17 移除了这种耦合。现在这两个数据库拥有独立的 `SQLiteOpenHelper` 实例，并且在正常操作中不再附加在一起：

```
Source: frameworks/base/services/core/java/com/android/server/accounts/AccountsDb.java
```

- `CeDatabaseHelper` 和 `DeDatabaseHelper` 是独立的 `SQLiteOpenHelper` 子类，各自拥有自己的连接。
- 两个辅助类都在 `onConfigure()` 中调用 `db.enableWriteAheadLogging()`，因此每个数据库独立使用 WAL 日志模式。
- 仅涉及 CE 的操作不再在 DE 数据库上打开事务，因此 CE 写入不会阻塞在 DE 锁上（反之亦然）。

这项工作是在 `com.android.server.accounts.detach_de_ce` aconfig（AOSP 配置）标志后面开发的，并在 17 中移除此标志后成为默认行为，因此解耦路径是 17 设备上的唯一路径。`attachCeDatabase()` 方法仍然存在，用于在首次启动时将前 Nougat（Nougat）时代的数据库迁移到分离布局中，但稳态的读写操作通过两个独立的辅助类完成。

```mermaid
graph TD
    subgraph "Before: attached + shared transaction"
        AMS1[AccountManagerService]
        DEH1["DeDatabaseHelper<br/>accounts_de.db"]
        AMS1 -->|"ATTACH accounts_ce.db<br/>single DE transaction"| DEH1
        DEH1 -.attached.-> CE1["accounts_ce.db"]
    end

    subgraph "Android 17: independent helpers + WAL"
        AMS2[AccountManagerService]
        DEH2["DeDatabaseHelper<br/>accounts_de.db (WAL)"]
        CEH2["CeDatabaseHelper<br/>accounts_ce.db (WAL)"]
        AMS2 -->|DE ops| DEH2
        AMS2 -->|CE ops| CEH2
    end
```

一项相关的优化收紧了 `invalidateAuthToken`：查找要删除的令牌的 SQL 现在在同一查询中返回令牌类型和所属账户名称，因此服务不再发出第二轮查询来将账户 ID 映射回名称。净效果是减少了每个凭据刷新都会命中的热路径上的数据库往返次数。

```
Source: frameworks/base/services/core/java/com/android/server/accounts/AccountsDb.java
```

### 32.6.2 合并的账户移除广播

当账户被移除时，`AccountManagerService` 会向每个感兴趣的包发送定向的 `AccountManager.ACTION_ACCOUNT_REMOVED` 广播。之前，一次移除突发（例如拆除工作资料，或删除同一类型的多个账户）可能会产生一场广播风暴。Android 17 使用广播投递组机制将它们合并：

```
Source: frameworks/base/services/core/java/com/android/server/accounts/AccountManagerService.java
```

```java
// sendAccountRemovedBroadcast() in AccountManagerService
final Bundle options = BroadcastOptions.makeBasic()
        .setDeliveryGroupPolicy(BroadcastOptions.DELIVERY_GROUP_POLICY_MOST_RECENT)
        .setDeliveryGroupMatchingKey(
                AccountManager.ACTION_ACCOUNT_REMOVED,
                account.name + "/" + account.type)
        .toBundle();
mContext.sendBroadcastAsUser(intent, new UserHandle(userId),
        null /* receiverPermission */, options);
```

通过 `DELIVERY_GROUP_POLICY_MOST_RECENT` 和匹配键 `name/type`，系统在多个广播排队时只保留给定账户的最新待决广播，而不是投递每一个中间广播。此更改是在 `coalesce_account_removed_broadcast` aconfig 标志后面开发的，清理后使合并投递成为 17 上的默认行为。

### 32.6.3 净化同步额外数据（Sync Extras）

`ContentResolver.requestSync()` 允许一个应用在另一个应用中安排同步，并传递任意额外数据的 `Bundle`。因为这些额外数据会被 `SyncStorageEngine` 持久化并在稍后重放，恶意或有缺陷的调用方可能将过大或深层嵌套的数据推入系统状态。Android 17 在构建 `SyncOperation` 时对额外数据进行净化和边界检查：

```
Source: frameworks/base/services/core/java/com/android/server/content/SyncOperation.java
```

```java
private static final int MAX_SYNC_EXTRA_STRING_LENGTH = 127;
private static final int MAX_SYNC_EXTRA_ARRAY_LENGTH = 10;
```

`sanitizeAndCheckSyncExtras()` 强制执行以下规则：

| 规则 | 行为 |
|------|------|
| 字符串值长度超过 127 个字符 | 截断至 127 个字符（记录日志） |
| 字符串/基本类型数组长度超过 10 个元素 | 拒绝，抛出 `IllegalArgumentException` |
| 嵌套的 `Bundle` | 拒绝，抛出 `IllegalArgumentException` |
| 不支持的值类型 | 拒绝，抛出 `IllegalArgumentException` |

当净化抛出异常时，`SyncManager` 在创建 `SyncOperation` 期间捕获该异常并丢弃同步请求，而不是让格式错误的额外数据到达持久存储或同步适配器。这是一项纵深防御更改：合法的同步额外数据（少量布尔值和字符串）不受影响，而有问题的载荷在入口处被拒绝。

### 32.6.4 从主线程移出的 SyncManager 接收器

`SyncManager` 为连接变化、账户变化、包变化和启动完成注册广播接收器。早期版本在主线程上分发这些广播，处理程序可能因其他系统服务持有的锁而阻塞。Android 17 将 `SyncManager` 的接收器和调度工作运行在它自己的专用处理线程上，而不是主线程：

```
Source: frameworks/base/services/core/java/com/android/server/content/SyncManager.java
```

```java
mThread = new HandlerThread("SyncManager",
        android.os.Process.THREAD_PRIORITY_BACKGROUND);
mThread.start();
mSyncHandler = new SyncHandler(mThread.getLooper());
```

接收器注册在 `mSyncHandler` 上，而不是默认的主 `Looper`，因此同步调度期间缓慢的锁获取不再拖慢 `system_server` 主线程。同样的更改也停止了仅仅为了检查 `JobScheduler` 是否已连接而反复获取锁的操作。此更改受 `com.android.server.am.syncmanager_off_main_thread` 标志控制，后来被清理，使得脱离主线程的行为成为默认行为。

### 32.6.5 并发增强

Android 17 还修复了 `AccountManagerService` 中一组可能导致 `system_server` 死锁的锁定顺序错误。修复涉及共享账户重命名路径（`renameSharedAccountAsUser`）和权限授予路径（`grantAppPermission`），另有一个修复防止在账户工作进行中移除用户时发生崩溃：

```
Source: frameworks/base/services/core/java/com/android/server/accounts/AccountManagerService.java
```

这些不是 API 更改，但对于任何调试源自 `AccountManagerService` 的 ANR（应用无响应）或看门狗（watchdog）杀死的开发者来说都很重要：在 17 上，数据库和广播路径以一致的顺序获取锁，并且 32.6.1 中的 CE/DE 解耦减少了那些死锁所依赖的跨数据库锁定。
## 32.7 动手试试

### 练习 32.1：列出所有账户

枚举设备上的所有账户：

```java
import android.accounts.Account;
import android.accounts.AccountManager;

public class AccountLister {

    public void listAccounts(Context context) {
        AccountManager am = AccountManager.get(context);

        // List all visible accounts
        Account[] accounts = am.getAccounts();
        System.out.println("Found " + accounts.length + " accounts:");
        for (Account account : accounts) {
            System.out.println("  " + account.name + " (" + account.type + ")");
        }

        // List accounts by type
        Account[] googleAccounts = am.getAccountsByType("com.google");
        System.out.println("Google accounts: " + googleAccounts.length);

        // List all authenticator types
        AuthenticatorDescription[] authenticators =
            am.getAuthenticatorTypes();
        System.out.println("Registered authenticators:");
        for (AuthenticatorDescription auth : authenticators) {
            System.out.println("  Type: " + auth.type);
            System.out.println("  Package: " + auth.packageName);
        }
    }
}
```

**观察要点：**

- 账户可见性（Account visibility）会限制你的应用能看到的账户
- 每种账户类型对应一个已注册的认证器（Authenticator）
- 同一类型的账户可以存在多个（例如，多个 Google 账户）

---

### 练习 32.2：自定义认证器

构建一个最小化的账户认证器：

```java
// 1. Authenticator
public class DemoAuthenticator extends AbstractAccountAuthenticator {
    private final Context context;

    public DemoAuthenticator(Context context) {
        super(context);
        this.context = context;
    }

    @Override
    public Bundle addAccount(AccountAuthenticatorResponse response,
            String accountType, String authTokenType,
            String[] requiredFeatures, Bundle options) {
        // For demo: add account directly without UI
        Account account = new Account("demo@example.com", accountType);
        AccountManager am = AccountManager.get(context);
        am.addAccountExplicitly(account, "password123", null);
        am.setAuthToken(account, "full_access", "demo-token-12345");

        Bundle result = new Bundle();
        result.putString(AccountManager.KEY_ACCOUNT_NAME, account.name);
        result.putString(AccountManager.KEY_ACCOUNT_TYPE, account.type);
        return result;
    }

    @Override
    public Bundle getAuthToken(AccountAuthenticatorResponse response,
            Account account, String authTokenType, Bundle options) {
        AccountManager am = AccountManager.get(context);
        String token = am.peekAuthToken(account, authTokenType);

        if (token != null && !token.isEmpty()) {
            Bundle result = new Bundle();
            result.putString(AccountManager.KEY_ACCOUNT_NAME, account.name);
            result.putString(AccountManager.KEY_ACCOUNT_TYPE, account.type);
            result.putString(AccountManager.KEY_AUTHTOKEN, token);
            return result;
        }

        // No token available -- would normally prompt for credentials
        Bundle result = new Bundle();
        result.putInt(AccountManager.KEY_ERROR_CODE, 1);
        result.putString(AccountManager.KEY_ERROR_MESSAGE, "No token");
        return result;
    }

    @Override
    public String getAuthTokenLabel(String authTokenType) {
        return "Full Access";
    }

    @Override
    public Bundle hasFeatures(AccountAuthenticatorResponse response,
            Account account, String[] features) {
        Bundle result = new Bundle();
        result.putBoolean(AccountManager.KEY_BOOLEAN_RESULT, false);
        return result;
    }

    @Override
    public Bundle confirmCredentials(AccountAuthenticatorResponse response,
            Account account, Bundle options) { return null; }

    @Override
    public Bundle updateCredentials(AccountAuthenticatorResponse response,
            Account account, String authTokenType, Bundle options) {
        return null;
    }

    @Override
    public Bundle editProperties(AccountAuthenticatorResponse response,
            String accountType) { return null; }
}

// 2. Service
public class AuthService extends Service {
    private DemoAuthenticator authenticator;

    @Override
    public void onCreate() {
        authenticator = new DemoAuthenticator(this);
    }

    @Override
    public IBinder onBind(Intent intent) {
        return authenticator.getIBinder();
    }
}
```

```xml
<!-- AndroidManifest.xml -->
<service android:name=".AuthService" android:exported="true">
    <intent-filter>
        <action android:name="android.accounts.AccountAuthenticator" />
    </intent-filter>
    <meta-data
        android:name="android.accounts.AccountAuthenticator"
        android:resource="@xml/authenticator" />
</service>

<!-- res/xml/authenticator.xml -->
<account-authenticator
    xmlns:android="http://schemas.android.com/apk/res/android"
    android:accountType="com.example.demo"
    android:label="@string/app_name"
    android:icon="@mipmap/ic_launcher"
    android:smallIcon="@mipmap/ic_launcher" />
```

**观察要点：**

- 该认证器会出现在「设置 > 账户」中
- `getIBinder()` 返回 Transport 桩（stub），`AccountManagerService` 会绑定到此桩
- `addAccountExplicitly()` 直接写入账户数据库
- 认证令牌（Auth token）会被缓存，并可通过 `peekAuthToken()` 获取

---

### 练习 32.3：自定义同步适配器

构建一个与上述认证器配合使用的同步适配器：

```java
// 1. Sync Adapter
public class DemoSyncAdapter extends AbstractThreadedSyncAdapter {
    private static final String TAG = "DemoSync";

    public DemoSyncAdapter(Context context, boolean autoInitialize) {
        super(context, autoInitialize);
    }

    @Override
    public void onPerformSync(Account account, Bundle extras,
            String authority, ContentProviderClient provider,
            SyncResult syncResult) {
        Log.i(TAG, "Starting sync for " + account.name);
        Log.i(TAG, "Authority: " + authority);
        Log.i(TAG, "Extras: " + extras);

        try {
            // Simulate network fetch
            Thread.sleep(2000);

            // Report success
            syncResult.stats.numInserts = 5;
            syncResult.stats.numUpdates = 3;
            Log.i(TAG, "Sync complete: 5 inserts, 3 updates");

        } catch (InterruptedException e) {
            Log.e(TAG, "Sync interrupted", e);
            syncResult.stats.numIoExceptions++;
        }
    }
}

// 2. Service
public class SyncService extends Service {
    private static DemoSyncAdapter syncAdapter;
    private static final Object LOCK = new Object();

    @Override
    public void onCreate() {
        synchronized (LOCK) {
            if (syncAdapter == null) {
                syncAdapter = new DemoSyncAdapter(this, true);
            }
        }
    }

    @Override
    public IBinder onBind(Intent intent) {
        return syncAdapter.getSyncAdapterBinder();
    }
}
```

```xml
<!-- AndroidManifest.xml -->
<service android:name=".SyncService" android:exported="true">
    <intent-filter>
        <action android:name="android.content.SyncAdapter" />
    </intent-filter>
    <meta-data
        android:name="android.content.SyncAdapter"
        android:resource="@xml/syncadapter" />
</service>

<!-- You also need a stub ContentProvider -->
<provider
    android:name=".StubProvider"
    android:authorities="com.example.demo.provider"
    android:exported="false"
    android:syncable="true" />

<!-- res/xml/syncadapter.xml -->
<sync-adapter
    xmlns:android="http://schemas.android.com/apk/res/android"
    android:contentAuthority="com.example.demo.provider"
    android:accountType="com.example.demo"
    android:userVisible="true"
    android:supportsUploading="true"
    android:allowParallelSyncs="false"
    android:isAlwaysSyncable="true" />
```

手动触发一次同步：

```java
Account account = new Account("demo@example.com", "com.example.demo");
Bundle extras = new Bundle();
extras.putBoolean(ContentResolver.SYNC_EXTRAS_MANUAL, true);
extras.putBoolean(ContentResolver.SYNC_EXTRAS_EXPEDITED, true);
ContentResolver.requestSync(account, "com.example.demo.provider", extras);
```

**观察要点：**

- 同步适配器会自动在后台线程中运行
- `SyncManager` 在任务触发时会调用 `onPerformSync`
- 即使你不使用内容提供器（ContentProvider），也需要提供其桩实现
- `isAlwaysSyncable="true"` 表示默认启用同步

---

### 练习 32.4：定期同步配置

设置并监控定期同步：

```java
// Schedule periodic sync every 15 minutes with 5 minute flex
Account account = new Account("demo@example.com", "com.example.demo");
String authority = "com.example.demo.provider";

// Enable auto-sync
ContentResolver.setSyncAutomatically(account, authority, true);

// Add periodic sync
ContentResolver.addPeriodicSync(
    account, authority, Bundle.EMPTY, 15 * 60  // 15 minutes
);

// Monitor sync status
new Handler(Looper.getMainLooper()).postDelayed(() -> {
    boolean active = ContentResolver.isSyncActive(account, authority);
    boolean pending = ContentResolver.isSyncPending(account, authority);
    boolean autoSync = ContentResolver.getSyncAutomatically(account, authority);
    boolean masterSync = ContentResolver.getMasterSyncAutomatically();

    Log.i("SyncStatus", "Active: " + active);
    Log.i("SyncStatus", "Pending: " + pending);
    Log.i("SyncStatus", "Auto-sync: " + autoSync);
    Log.i("SyncStatus", "Master sync: " + masterSync);

    // Get list of active syncs
    List<SyncInfo> activeSyncs = ContentResolver.getCurrentSyncs();
    for (SyncInfo info : activeSyncs) {
        Log.i("SyncStatus", "Active sync: " + info.account.name +
            " / " + info.authority);
    }
}, 5000);
```

**观察要点：**

- 定期同步在内部通过 JobScheduler 进行调度
- 灵活窗口（flex window）允许省电的批量处理
- 主同步开关会覆盖每个权限的设置
- `getCurrentSyncs()` 会显示所有正在执行的同步

---

### 练习 32.5：使用 dumpsys 调试

使用 `dumpsys` 检查账户和同步状态：

```bash
# Dump account information
adb shell dumpsys account

# Key sections:
# - User accounts and their types
# - Registered authenticators
# - Token cache state
# - Visibility settings

# Dump sync state
adb shell dumpsys content

# Key sections:
# - Sync adapters registered
# - Sync status per authority
# - Pending syncs
# - Active syncs
# - Sync history (recent successes/failures)
# - Backoff state
# - Periodic sync schedule

# Force a sync via adb
adb shell content sync --account demo@example.com \
    --authority com.example.demo.provider

# List sync adapters
adb shell dumpsys content | grep -A2 "Sync Adapters"

# Check JobScheduler for pending sync jobs
adb shell dumpsys jobscheduler | grep -i sync

# Monitor sync in real-time
adb logcat -s SyncManager:V SyncJobService:V
```

**观察要点：**

- `dumpsys account` 显示每个用户及其认证器的所有账户
- `dumpsys content` 显示完整的同步状态机
- 对于失败的适配器，退避延迟（backoff delays）会累积
- 定期同步会显示为 JobScheduler 任务

---

### 练习 32.6：源码探索

探索账户和同步相关的源代码：

```bash
# Count AccountManagerService lines
wc -l frameworks/base/services/core/java/com/android/server/accounts/AccountManagerService.java
# Typically 6000+ lines

# Count SyncManager lines
wc -l frameworks/base/services/core/java/com/android/server/content/SyncManager.java
# Typically 3000+ lines

# Find all AIDL interfaces for accounts
find frameworks/base/core/java/android/accounts/ -name "*.aidl"
# IAccountManager.aidl
# IAccountAuthenticator.aidl
# IAccountAuthenticatorResponse.aidl
# IAccountManagerResponse.aidl
# Account.aidl
# AuthenticatorDescription.aidl

# See the account database schema
grep "CREATE TABLE" \
    frameworks/base/services/core/java/com/android/server/accounts/AccountsDb.java

# Find sync-related broadcast actions
grep "ACTION_" \
    frameworks/base/core/java/android/accounts/AccountManager.java \
    | head -10

# Check sync operation reasons
grep "REASON_" \
    frameworks/base/services/core/java/com/android/server/content/SyncOperation.java

# See SyncManagerConstants defaults
grep "DEF_" \
    frameworks/base/services/core/java/com/android/server/content/SyncManagerConstants.java
```

**观察要点：**

- `AccountManagerService` 的复杂性（超过 6000 行代码，管理多用户账户、认证器绑定和令牌缓存）
- `SyncManager` 与 `JobScheduler` 之间的紧密耦合
- `SyncStorageEngine` 中基于 XML/Proto 的持久化机制
- 同步配置选项的广度（退避、重试、定期、灵活窗口）
## 总结

「账户与同步（Account and Sync）」框架是 AOSP 中最古老、最稳定的子系统之一，自 API 等级 5 起就已成为 Android 的一部分。本章的关键架构洞见如下：

1. **可插拔的身份验证器（Pluggable authenticators）**——账户系统通过 `AbstractAccountAuthenticator` 实现了完全可扩展。每种账户类型都拥有自己的凭据管理和令牌生成逻辑。

2. **每用户双数据库存储（Two-database per-user storage）**——账户数据被拆分存储在「设备加密（Device-Encrypted）」和「凭据加密（Credential-Encrypted）」数据库中，以支持「直接启动（Direct Boot）」功能，同时保护敏感的凭据信息。

3. **带 LRU 淘汰机制的令牌缓存（Token caching with LRU eviction）**——`TokenCache` 提供了一个以（账户、令牌类型、包名、签名摘要）为键的内存型 LRU 缓存，旨在最大限度地减少与身份验证器的往返通信。

4. **与 JobScheduler 集成（JobScheduler integration）**——`SyncManager` 将所有调度工作委托给 `JobScheduler`，将每个 `SyncOperation` 转换为一个带有适当约束、退避策略和周期性的 `JobInfo`。

5. **指数退避（Exponential backoff）**——同步失败后会以可配置的指数退避策略重试（默认初始 30 秒，倍数因子 2 倍，最长 1 小时）。

6. **同步监控（Sync monitoring）**——对正在运行的同步进行网络进度监控；可检测并取消停滞的同步。

7. **两级自动同步（Two-level auto-sync）**——必须同时启用全局主开关和每个授权机构的开关，自动同步才能触发。

「账户与同步（Account and Sync）」框架展示了一个成熟的 Android 子系统模式：通过系统服务为上层提供干净的应用程序接口（API），而系统服务则把繁重的工作委托给可插拔组件（身份验证器和同步适配器），并配合持久化状态管理以及与平台调度基础设施的集成。