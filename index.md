--8<-- "README.md:coverage"
## 许可证

本书采用 [Apache 2.0 许可证（Apache License 2.0）](https://www.apache.org/licenses/LICENSE-2.0) 授权，与其所分析的 [Android 开源项目（Android Open Source Project）](https://source.android.com/) 的许可证保持一致。详见 [LICENSE](https://github.com/aospbooks/aosp-internal-book/blob/main/LICENSE) 文件。
## 如何导航

使用侧边栏按自下而上的顺序浏览 Android 架构各章节。每个章节内容独立，但均建立在前一章基础之上。
## 架构概览

```mermaid
graph TB
    subgraph "Part I-III: Foundation"
        BUILD[Build System] --> BOOT[Boot/Init]
        BOOT --> KERNEL[Kernel]
        KERNEL --> BIONIC[Bionic/Linker]
        BIONIC --> BINDER[Binder IPC]
        BINDER --> HAL[HAL]
    end
    subgraph "Part IV-V: Services & Runtime"
        HAL --> NATIVE[Native Services]
        NATIVE --> ART[ART Runtime]
    end
    subgraph "Part VI-VII: Framework"
        ART --> SYSTEM[system_server]
        SYSTEM --> WMS[Window/Display]
        SYSTEM --> PMS[Package Manager]
        SYSTEM --> SERVICES[Framework Services]
    end
    subgraph "Part VIII-XII: Features"
        SERVICES --> CONNECTIVITY[Connectivity]
        SERVICES --> SECURITY[Security]
        SERVICES --> UI[UI Framework]
        SERVICES --> APPS[System Apps]
        SERVICES --> AI[AI/ML]
    end
    subgraph "Part XIII-XV: Platform"
        APPS --> INFRA[Infrastructure]
        INFRA --> DEVICES[Device Support]
        DEVICES --> ROM[Custom ROM]
    end
```
## 支持本项目

如果本书帮助您理解了 AOSP，请考虑表达您的支持：

- 在 GitHub 上给 [仓库](https://github.com/aospbooks/aosp-internal-book) 加星，以便其他开发者能找到它。
- 通过 [问题跟踪器](https://github.com/aospbooks/aosp-internal-book/issues) 报告错误或提出改进建议。
- 将本书分享给从事 Android 工作的同事和社区。

星标和反馈是证明这项工作有用的主要标志，它们也激励着持续的写作和审阅。