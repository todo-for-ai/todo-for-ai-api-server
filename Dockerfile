# Todo for AI - 后端 Dockerfile

FROM python:3.11-slim

# 设置工作目录
WORKDIR /app

# 设置环境变量
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    FLASK_APP=app.py \
    FLASK_ENV=production \
    PORT=50110 \
    HOST=0.0.0.0

# 安装系统依赖
RUN apt-get update && apt-get install -y \
    gcc \
    default-libmysqlclient-dev \
    pkg-config \
    curl \
    && rm -rf /var/lib/apt/lists/*

# 复制依赖文件与 vendored 的 personal-assistant-backend（包 personal_agent）wheel
# （requirements 用仓库内 wheel，构建自包含）
COPY requirements.txt .
COPY vendor/ ./vendor/

# 安装 Python 依赖（含独立包 personal-agent / import personal_agent；本地可用 .dockerignore 外置源码）
# 国内镜像偶发断流（ProtocolError/RemoteDisconnected），失败自动重试整轮。
RUN set -eux; \
    ok=0; \
    for attempt in 1 2 3 4 5; do \
        if [ -n "${PIP_INDEX_URL:-}" ]; then \
            pip install --timeout 180 --retries 20 --no-cache-dir \
                -i "$PIP_INDEX_URL" -r requirements.txt && ok=1 && break; \
        else \
            pip install --timeout 180 --retries 20 --no-cache-dir \
                -r requirements.txt && ok=1 && break; \
        fi; \
        echo "pip 第 $attempt 次失败，5s 后重试"; \
        sleep 5; \
    done; \
    [ "$ok" = "1" ] || exit 1

# 复制应用代码
COPY . .

# 创建必要的目录
RUN mkdir -p uploads logs

# 设置权限
RUN chmod +x app.py

# 创建非root用户
RUN groupadd -r appuser && useradd -r -g appuser appuser
RUN chown -R appuser:appuser /app
USER appuser

# 健康检查
HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
    CMD curl -f http://localhost:${PORT}/todo-for-ai/api/v1/health || exit 1

# 暴露端口
EXPOSE ${PORT}

# 启动命令
CMD ["sh", "-c", "gunicorn --bind ${HOST}:${PORT} --workers 4 --timeout 120 app:app"]
