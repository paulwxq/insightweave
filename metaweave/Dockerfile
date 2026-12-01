# MetaWeave 应用镜像（doc 13 §5.1 / 13.1 §3–7；依赖分层见 doc 17 §2.2）
FROM docker.io/library/python:3.12.16-slim-bookworm@sha256:935c3c5b12357a7e10caa9c1e6ca5692344d97cf229832ef584be2cec9fc03df

ENV TZ=Asia/Shanghai
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl tzdata libstdc++6 libgcc-s1 \
    && rm -rf /var/lib/apt/lists/*

RUN python -m pip install --no-cache-dir uv==0.11.2

WORKDIR /app/metaweave
# 第一步：依赖层。只复制依赖声明并安装第三方依赖，暂不安装根包；此后改源码、配置或 README 时保持缓存。
# 本项目是 editable 包，根包在第二步用这里的 .venv 构建。锁定的 setuptools 随 pymilvus 装入，
# 版本须满足 pyproject.toml 的 [build-system].requires（deploy/tests 的契约测试核对）。
COPY metaweave/pyproject.toml metaweave/uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    UV_LINK_MODE=copy uv sync --frozen --no-dev --extra platform --python /usr/local/bin/python \
    --no-python-downloads --no-install-project

# 第二步：源码层。复制源码后安装根包（editable，提供 metaweave CLI）。
# 构建后端取上一步 .venv 里的 setuptools：只对根包关闭构建隔离并断网，uv 不再为根包向 PyPI
# 复核构建依赖；--no-cache 让本次同步不读写包缓存，因此依赖层的缓存挂载与这一步互不影响。
COPY metaweave/README.md ./
COPY metaweave/metaweave ./metaweave
COPY metaweave/backend ./backend
COPY metaweave/services ./services
COPY metaweave/configs ./configs
COPY metaweave/db ./db
COPY metaweave/scripts ./scripts
RUN --network=none uv sync --frozen --no-dev --extra platform --python /usr/local/bin/python \
    --no-python-downloads --no-build-isolation-package metaweave --no-cache

# 部署运行时与契约（doc 13 §5.1；任务 2A 产物）
COPY deploy/contract.json /app/deploy/contract.json
COPY deploy/runtime/ /app/deploy/runtime/
COPY deploy/scripts/init_platform.py /app/deploy/scripts/init_platform.py
COPY deploy/scripts/smoke.py /app/deploy/scripts/smoke.py

ENV PATH="/app/metaweave/.venv/bin:$PATH"
ENV PYTHONPATH="/app:/app/metaweave"

EXPOSE 8001
CMD ["uvicorn", "backend.api.logged_app:create_logged_app", "--factory", "--no-access-log", "--host", "0.0.0.0", "--port", "8001", "--timeout-graceful-shutdown", "120"]
