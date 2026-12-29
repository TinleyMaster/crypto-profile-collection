FROM python:3.11-slim

WORKDIR /app

# 安装系统依赖（psycopg 需要 gcc/libpq-dev，supervisor 用于多进程管理）
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl gcc libpq-dev supervisor \
    && rm -rf /var/lib/apt/lists/*

# 复制 workbench 依赖并安装
COPY 05_代码与脚本/workbench/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

# 安装 Playwright 浏览器二进制与系统依赖（tokenomics 爬取依赖 chromium headless shell）。
# install-deps 补齐 libnss3 等共享库；playwright install 下载浏览器到脚本默认查找的
# /root/.cache/ms-playwright，避免容器重建后出现 "Executable doesn't exist" 报错。
RUN apt-get update && playwright install-deps chromium \
    && playwright install chromium \
    && rm -rf /var/lib/apt/lists/*

# crawl4ai 经 patchright 驱动浏览器（P1.5 缺口补强）。缺这段时
# crawl4ai_client 会 import 成功但 crawl() 静默返回 None —— 基本面整章空。
RUN python -m patchright install chromium \
    && rm -rf /var/lib/apt/lists/*

# 复制 scripts 源码（数据处理模块）
COPY 05_代码与脚本/scripts/src /app/scripts/src
COPY 05_代码与脚本/scripts/sql /app/scripts/sql
COPY 05_代码与脚本/scripts/bin /app/scripts/bin
COPY 05_代码与脚本/scripts/migrations /app/scripts/migrations
# pyproject.toml 用于把 crypto_research 装成可编辑包 —— 否则
# `import crypto_research` 需要 PYTHONPATH=/app/scripts/src 才能成功，
# 而 SKILL 文档让 AI 直接 `from crypto_research.clients... import ...`。
COPY 05_代码与脚本/scripts/pyproject.toml /app/scripts/pyproject.toml
RUN pip install --no-cache-dir -e /app/scripts
# 复制脚本数据缓存（trade_params_events.csv 等回测事件缓存，缺失时 load_events()
# 会走重 SQL 重建、容器内静默数十分钟并被卡死收割器误杀 —— 必须随镜像打入）
COPY 05_代码与脚本/scripts/data /app/scripts/data

# 复制 workbench 应用
COPY 05_代码与脚本/workbench/*.py /app/
COPY 05_代码与脚本/workbench/market_rules.yaml /app/market_rules.yaml
COPY 05_代码与脚本/workbench/kol /app/kol
COPY 05_代码与脚本/workbench/catalyst /app/catalyst
COPY 05_代码与脚本/workbench/depth /app/depth
COPY 05_代码与脚本/workbench/templates /app/templates
COPY 05_代码与脚本/workbench/static /app/static
COPY 05_代码与脚本/workbench/supervisord.conf /app/supervisord.conf

# 文档存储目录
RUN mkdir -p /app/docs_storage

ENV PYTHONUNBUFFERED=1
ENV PYTHONIOENCODING=utf-8

EXPOSE 9999

# supervisord 同时拉起 gunicorn(web) + scheduler(定时任务) + kol_daemon(KOL轮询)
# PORT 环境变量由 Zeabur 自动注入（默认 9999），supervisord 通过 %(ENV_PORT)s 读取
CMD ["supervisord", "-c", "/app/supervisord.conf"]
