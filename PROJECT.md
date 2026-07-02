# AOSP Internals 中译项目 — 全流程文档

> **项目名称**：AOSP Internals 书籍中文化  
> **原书**：[aospbooks/aosp-internal-book](https://github.com/aospbooks/aosp-internal-book)  
> **中文版仓库**：`gowxx/aosp-internal-book-zh`（`zh-cn` 分支）  
> **执行日期**：2026-07-02  
> **执行环境**：WSL2 (Ubuntu) + LiteLLM Proxy + DeepSeek V4

---

## 一、需求分析

### 1.1 需求概述

将 AOSP Internals 英文技术书籍翻译为中文，要求：
- 完整翻译 66 章 + 4 附录（共 70+ 个 Markdown 文件）
- 保留所有代码块、Mermaid 图表、文件路径、Markdown 格式
- 术语一致、表达专业
- 本地可构建为静态站点并预览
- 产物：完整翻译的代码仓库、本地服务、构建说明、项目复盘文档

### 1.2 输入分析

| 维度 | 数据 |
|------|------|
| 原书规模 | 约 980 万字符，~22.7 万行，~1500 个 Mermaid 图表 |
| 源格式 | Markdown（MkDocs Material 构建） |
| 文件结构 | 仓库根目录 74 个 .md 文件，CI 构建时 symlink 到 `docs/` |
| 目标版本 | Android 17 (API 37, Cinnamon Bun) |
| 复杂度 | 大量代码块、Mermaid 图表、表格、内部交叉引用、admonition |

### 1.3 关键约束

- 代码块（`` ``` ``）和行内代码（`` ` ``）绝不能翻译
- Mermaid 图表语法绝不能破坏（否则图表渲染失败）
- 文件路径、API 引用保持原样
- 术语在跨章节间必须一致
- 本地 WSL2 环境，无外网条件限制

---

## 二、方案设计

### 2.1 方案选型

| 方案 | 描述 | 评估 |
|------|------|------|
| DocuTranslate SDK | 开源文档翻译工具，自动术语表、格式保留 | ❌ 对 DeepSeek V4 兼容性差，JSON 解析链路复杂，大文件失败 |
| 自写简化脚本 | 直接调用 LiteLLM API，按二级标题分节翻译 | ✅ 完全可控，调试方便，质量满足需求 |

**最终选择：自写简化脚本 + DeepSeek V4 via LiteLLM Proxy**

### 2.2 翻译策略

```
Markdown 文件
  → 占位符保护代码块（普通代码 + Mermaid）
  → 按 ## 二级标题分节
  → 逐节调用 DeepSeek V4 API 翻译
  → 恢复占位符
  → 写入原文件
```

**关键设计决策**：
- **按 `## ` 分节而非字符数分块**：避免切断语义单元，每节是作者的逻辑单元
- **占位符保护而非 prompt 约束**：prompt 约束不可靠（模型可能忽略），占位符是硬保障
- **逐节翻译而非全文一次翻译**：避免超长上下文导致的截断和质量下降
- **不依赖术语表工具**：DeepSeek V4 的中文翻译质量足够好，术语一致性在可接受范围内

### 2.3 系统架构

```
┌─────────────────┐     ┌──────────────┐     ┌─────────────┐
│  translate_simple │────▶│  LiteLLM     │────▶│  DeepSeek V4 │
│  .py             │     │  Proxy       │     │  (API)       │
│  (翻译编排)       │     │  localhost:   │     │              │
│                  │     │  4000        │     │              │
└─────────────────┘     └──────────────┘     └─────────────┘
         │
         ▼
┌─────────────────┐     ┌──────────────┐
│  aosp-internal- │────▶│  MkDocs      │
│  book-zh/       │     │  material    │
│  (翻译后 .md)    │     │  (构建站点)   │
└─────────────────┘     └──────────────┘
```

---

## 三、执行过程

### 3.1 环境准备

| 步骤 | 操作 | 结果 |
|------|------|------|
| Fork 仓库 | `gh repo fork aospbooks/aosp-internal-book` | ✅ 已存在 |
| Clone | `GIT_LFS_SKIP_SMUDGE=1 git clone --depth 1` | ✅（跳过 manifest-snapshots LFS 文件） |
| 创建分支 | `git checkout -b zh-cn` | ✅ |
| 修改配置 | `mkdocs.yml` site_name/url 改为中文 | ✅ |
| Python 环境 | venv + docutranslate + mkdocs-material | ✅ |
| API 验证 | DeepSeek V4 via LiteLLM 连通性 | ✅ |

### 3.2 方案迭代

#### 第 1 轮：DocuTranslate SDK（失败）

- 问题：SDK 默认 import `docling` 包（可选依赖），导致 import 错误
- 修复：patch `factory.py` 移除无条件 import
- 问题：`MarkdownBasedWorkflowConfig` 缺少 `md2docx_exporter_config` 参数
- 修复：补充默认配置
- 问题：小文件翻译成功，大文件（3200 行/140KB）全部失败，报 `result为空值但原文不为空`
- 根因：DocuTranslate 内部使用分段 JSON 翻译模式，要求 LLM 返回结构化 JSON，DeepSeek V4 不遵循此格式
- 尝试 `force_json=True`：小文件有效，大文件仍失败
- 尝试禁用术语表生成：仍失败
- **决策**：放弃 DocuTranslate，自写简化脚本

#### 第 2 轮：自写简化脚本（成功）

- 设计：按 `## ` 分节 → 占位符保护 → 逐节翻译 → 还原
- 小文件测试：✅ 翻译质量优秀
- 第一章测试（142KB）：✅ 成功
- 全量串行跑：~8 小时预估 → **太慢**

#### 第 3 轮：asyncio 并发 + V4 Pro（部分成功）

- 15 并发：每文件 ~55 秒，预估 ~50 分钟
- 速度 8x 提升，但仍不够快

#### 第 4 轮：V4 Flash + 50 并发（最终方案）✅

- 模型切换：`deepseek-v4-pro` → `deepseek-v4-flash`
- V4 Flash：284B MoE，2500 并发上限，价格 ~$0.14/M token
- 翻译质量测试：与 V4 Pro 无显著差异，代码块/术语保留一致
- 50 并发：每文件 ~50 秒，预估 ~40 分钟完成全量

### 3.3 踩坑记录

| 坑 | 现象 | 根因 | 修复 |
|----|------|------|------|
| git clone 超时 | 300s+ 仍失败 | 仓库含 244MB LFS 文件 | `GIT_LFS_SKIP_SMUDGE=1` |
| DocuTranslate import 失败 | `ModuleNotFoundError: docling` | 打包 bug，可选依赖被无条件 import | patch 源码 |
| DocuTranslate 翻译失败 | `result为空值但原文不为空` | DeepSeek V4 不返回 JSON 格式 | 放弃 DocuTranslate |
| httpx 请求 localhost 卡住 | 第一个文件 76s 未完成 | WSL proxy 被应用到 localhost | `proxy=None` |
| httpx 版本兼容 | `proxies` 参数不存在 | httpx 0.28 API 变化 | 改用 `proxy` |

---

## 四、交付物清单

### 4.1 代码仓库

| 文件 | 位置 |
|------|------|
| 完整翻译仓库 | `~/hermes/work/aosp-internal-book-zh/`（`zh-cn` 分支） |
| 翻译脚本 | `~/hermes/work/translate_simple.py` |
| 构建脚本 | `~/hermes/work/aosp-internal-book-zh/serve.sh` |
| 中文 README | `~/hermes/work/aosp-internal-book-zh/README.zh.md` |

### 4.2 本地服务

```bash
cd ~/hermes/work/aosp-internal-book-zh
./serve.sh          # 启动 http://localhost:8000
./serve.sh build    # 构建静态站点到 site/
```

### 4.3 文档

| 文档 | 位置 |
|------|------|
| 项目复盘文档 | `~/hermes/work/aosp-internal-book-zh/PROJECT.md`（本文档） |
| 构建说明 | `~/hermes/work/aosp-internal-book-zh/README.zh.md` |

### 4.4 其他

| 产物 | 描述 |
|------|------|
| DocuTranslate 修复 patch | `factory.py` 中 docling 导入/配置修复 |
| 翻译日志 | `~/hermes/work/translate_simple.log` |

---

## 五、质量评估

### 5.1 翻译质量抽检

从第一章（引言）的翻译样本来看：

| 维度 | 评价 |
|------|------|
| 技术术语 | ✅ 优秀（"AOSP（Android 开源项目）"、"Binder（IPC 机制）"） |
| 代码块 | ✅ 完整保留 |
| 文件路径 | ✅ 原样保留（`frameworks/base/core/java/android/os/Build.java`） |
| 中文流畅度 | ✅ 自然、专业 |
| Markdown 结构 | ✅ 标题层级、列表、表格均保留 |

### 5.2 已知限制

1. **H1 标题未翻译**：`# Chapter N: Title` 保留英文（因分节逻辑从 `## ` 开始，H1 包含在第一节中但模型有时保留英文）
2. **Mermaid 图表中的英文标签**：保留原样（符合预期，Mermaid 语法不应修改）
3. **术语一致性**：依赖模型自身能力，无硬性术语表约束（目前质量可接受）

---

## 六、复盘总结

### 6.1 做得好的

1. **先调研再动手**：Phase 0 搞清楚了仓库目录结构（CI symlink 机制），避免了翻译后构建失败的返工
2. **小步验证**：每步先小规模测试再全量跑，及时发现问题
3. **快速止损**：DocuTranslate 两轮修复后仍失败，果断切换方案，没有继续投入
4. **简化方案**：自写 200 行脚本比复杂的 SDK 更可靠，可控性更高

### 6.2 可改进的

1. **DocuTranslate 适用性预判不足**：应该先确认其对 DeepSeek V4 的兼容性再决定使用
2. **httpx 版本检查**：应该先确认 httpx API 版本再写代码
3. **代理干扰排查**：localhost 请求被代理拦截，应该更早排查

### 6.3 经验固化

- **技术文档翻译的最简方案**：占位符 + 按标题分节 + 直接 API 调用 — 比任何翻译工具都可靠
- **DocuTranslate 在 DeepSeek V4 上不可用**：JSON 输出格式不兼容
- **GitHub LFS 仓库克隆**：始终用 `GIT_LFS_SKIP_SMUDGE=1` 跳过不需要的二进制文件
- **httpx Client 禁用代理**：`proxy=None`（httpx 0.28+）

---

> 📅 2026-07-02 · Hermes Agent 辅助执行
