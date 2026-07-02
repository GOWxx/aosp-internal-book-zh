#!/usr/bin/env python3
"""
简化翻译脚本 v2：asyncio 并发版。
用 LiteLLM API (DeepSeek V4) 翻译 Markdown 文件。
策略：按 ## 标题分节，保护代码块，15 并发翻译，保留顺序组装。
"""

import os
import re
import json
import time
import uuid
import asyncio
import httpx
from pathlib import Path

# ============================================================
# 配置
# ============================================================
REPO_DIR = Path("/home/gowxx/hermes/work/aosp-internal-book-zh")
LITELLM_URL = "http://localhost:4000/v1/chat/completions"
MODEL = "deepseek-v4-flash"
TARGET_LANG = "Chinese"
CONCURRENT = 50                              # 并发数（V4 Flash 2500 上限，保守用 50）

SKIP_FILES = {"README.md"}

SYSTEM_PROMPT = """你是专业的技术文档翻译专家。将英文 AOSP 技术文档翻译为中文。

规则：
1. 代码块（```...```）必须原封不动，内部绝不翻译
2. Mermaid 图表（以 ```mermaid 开头的代码块）必须原封不动
3. 行内代码（`...`）必须原封不动
4. 文件路径（如 frameworks/base/...）必须原封不动
5. HTML 标签和 Markdown 语法完整保留
6. 技术术语首次出现用「中文（English）」格式
7. 中文表达自然流畅、专业准确
8. 只输出翻译结果，不要加任何解释或注释"""


def get_api_key():
    env_path = Path.home() / ".hermes" / "litellm" / ".env"
    with open(env_path) as f:
        for line in f:
            if line.startswith("LITELLM_MASTER_KEY="):
                return line.strip().split("=", 1)[1].strip('"').strip("'")
    raise RuntimeError("LITELLM_MASTER_KEY not found")


def protect_code_blocks(text):
    """用占位符替换代码块（保护不被翻译）"""
    placeholders = {}

    def replace_mermaid(m):
        uid = f"__MERMAID_{uuid.uuid4().hex[:8]}__"
        placeholders[uid] = m.group(0)
        return uid
    text = re.sub(r'```mermaid.*?```', replace_mermaid, text, flags=re.DOTALL)

    def replace_code(m):
        uid = f"__CODE_{uuid.uuid4().hex[:8]}__"
        placeholders[uid] = m.group(0)
        return uid
    text = re.sub(r'```.*?```', replace_code, text, flags=re.DOTALL)

    return text, placeholders


def restore_code_blocks(text, placeholders):
    for uid, original in placeholders.items():
        text = text.replace(uid, original)
    return text


def split_by_sections(text):
    """按 ## 标题分节，保留标题行"""
    lines = text.split('\n')
    sections, current = [], []
    for line in lines:
        if line.startswith('## ') and current:
            sections.append('\n'.join(current))
            current = [line]
        else:
            current.append(line)
    if current:
        sections.append('\n'.join(current))
    return sections


async def translate_section(client, section, semaphore, retries=3):
    """异步翻译单个章节片段"""
    async with semaphore:
        for attempt in range(retries):
            try:
                resp = await client.post(LITELLM_URL, json={
                    "model": MODEL,
                    "messages": [
                        {"role": "system", "content": SYSTEM_PROMPT},
                        {"role": "user", "content": f"翻译以下 Markdown 内容为{TARGET_LANG}：\n\n{section}"}
                    ],
                    "temperature": 0.3,
                    "max_tokens": 16384,
                }, timeout=httpx.Timeout(connect=10, read=300, write=30, pool=10))
                resp.raise_for_status()
                data = resp.json()
                content = data["choices"][0]["message"]["content"]
                if content and len(content.strip()) > 10:
                    return content
            except Exception as e:
                if attempt < retries - 1:
                    await asyncio.sleep(2 ** attempt)
                else:
                    raise
        return section  # fallback: return original


async def translate_file(client, filepath, semaphore):
    """异步翻译单个 Markdown 文件（节内并发）"""
    name = filepath.name
    try:
        with open(filepath, 'r', encoding='utf-8') as f:
            content = f.read()

        # 保护代码块
        protected, placeholders = protect_code_blocks(content)

        # 分节
        sections = split_by_sections(protected)

        # 过滤纯占位符的节（不需要翻译）
        tasks = []
        indices = []
        for i, section in enumerate(sections):
            if all(line.strip().startswith('__') for line in section.split('\n') if line.strip()):
                continue
            tasks.append(translate_section(client, section, semaphore))
            indices.append(i)

        # 并发翻译所有有效节
        results = await asyncio.gather(*tasks)
        for idx, result in zip(indices, results):
            sections[idx] = result

        # 组装
        result = '\n'.join(sections)
        result = restore_code_blocks(result, placeholders)

        with open(filepath, 'w', encoding='utf-8') as f:
            f.write(result)

        return True, None
    except Exception as e:
        return False, str(e)


def get_md_files():
    files = []
    for f in sorted(REPO_DIR.glob("*.md")):
        if f.name in SKIP_FILES:
            continue
        if f.name[0].isdigit() or (f.name[0].isupper() and len(f.name) > 1 and f.name[1] == '-'):
            files.append(f)
        elif f.name in ("index.md", "00-frontmatter.md", "llms.txt"):
            files.append(f)
    return files


def is_translated(filepath):
    """检查文件是否已翻译（首行含中文）"""
    try:
        with open(filepath) as f:
            first = f.readline()
        return any('\u4e00' <= c <= '\u9fff' for c in first)
    except:
        return False


async def main():
    api_key = get_api_key()
    print(f"🔑 API Key: {'*' * 20}")
    print(f"⚡ 并发数: {CONCURRENT}")

    semaphore = asyncio.Semaphore(CONCURRENT)
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    async with httpx.AsyncClient(headers=headers, proxy=None) as client:
        md_files = get_md_files()

        # 跳过已翻译的文件
        remaining = [f for f in md_files if not is_translated(f)]
        skipped = len(md_files) - len(remaining)
        total_chars = sum(len(f.read_text(encoding='utf-8')) for f in remaining)

        print(f"\n📂 共 {len(md_files)} 个文件，已翻译 {skipped}，待翻译 {len(remaining)}（约 {total_chars:,} 字符）\n")

        success = 0
        failed = []
        t_start = time.time()

        for i, filepath in enumerate(remaining):
            name = filepath.name
            size = os.path.getsize(filepath)
            print(f"[{i+1}/{len(remaining)}] 📝 {name} ({size:,}B) ...", end=" ", flush=True)

            t0 = time.time()
            ok, err = await translate_file(client, filepath, semaphore)
            elapsed = time.time() - t0

            if ok:
                success += 1
                # 验证首行
                with open(filepath) as f:
                    first = f.readline().strip()[:60]
                print(f"✅ {elapsed:.1f}s | {first}")
            else:
                failed.append((name, err))
                print(f"❌ {elapsed:.1f}s | {err[:60]}")

        total_elapsed = time.time() - t_start
        print(f"\n{'='*60}")
        print(f"⏱  总耗时: {total_elapsed/60:.1f} 分钟")
        print(f"✅ 成功: {success}/{len(remaining)}")
        print(f"⏭  跳过: {skipped}")
        print(f"❌ 失败: {len(failed)}")
        for name, err in failed:
            print(f"  - {name}: {err}")


if __name__ == "__main__":
    asyncio.run(main())
