#!/bin/bash
# ============================================================
# AOSP 内部原理（中文版）— 本地构建与预览脚本
# ============================================================
# 用法:
#   ./serve.sh          # 启动本地预览服务 (http://localhost:8000)
#   ./serve.sh build     # 仅构建静态站点 (输出到 site/)
#   ./serve.sh clean     # 清理构建产物
# ============================================================

set -e
REPO_DIR="$(cd "$(dirname "$0")" && pwd)"
VENV_PYTHON="$HOME/hermes/work/docutranslate-venv/bin/python3"

cd "$REPO_DIR"

# ---- 创建 docs/ 目录并建立符号链接（模拟 CI 流程）----
setup_docs() {
    echo "📁 创建 docs/ 符号链接..."
    rm -rf docs
    mkdir -p docs
    for f in [0-9]*.md [A-Z]-*.md index.md favicon.png llms.txt; do
        [ -f "$f" ] && ln -sf "../$f" "docs/$f"
    done
    ln -sfn ../javascripts docs/javascripts 2>/dev/null || true
    ln -sfn ../stylesheets docs/stylesheets 2>/dev/null || true
    echo "   已链接 $(ls docs/ | wc -l) 个条目"
}

# ---- 安装 MkDocs 依赖（如果未安装）----
install_deps() {
    if ! $VENV_PYTHON -c "import mkdocs" 2>/dev/null; then
        echo "📦 安装 MkDocs 依赖..."
        $VENV_PYTHON -m pip install mkdocs-material pymdown-extensions -q
    fi
}

case "${1:-serve}" in
    serve)
        install_deps
        setup_docs
        echo ""
        echo "🚀 启动本地预览服务..."
        echo "   浏览器访问: http://localhost:8000"
        echo "   按 Ctrl+C 停止"
        echo ""
        $VENV_PYTHON -m mkdocs serve
        ;;
    build)
        install_deps
        setup_docs
        echo "🔨 构建静态站点..."
        $VENV_PYTHON -m mkdocs build
        echo ""
        echo "✅ 构建完成！输出目录: $REPO_DIR/site/"
        echo "   用浏览器打开: file://$REPO_DIR/site/index.html"
        ;;
    clean)
        echo "🧹 清理构建产物..."
        rm -rf docs site .mermaid-png
        echo "   已清理"
        ;;
    *)
        echo "用法: $0 {serve|build|clean}"
        echo "  serve  - 启动本地预览服务 (http://localhost:8000)"
        echo "  build  - 构建静态站点到 site/"
        echo "  clean  - 清理构建产物"
        exit 1
        ;;
esac
