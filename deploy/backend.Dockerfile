# 以同一受控 DAG 构建非特权 backend 与同源受治理 operations 镜像。

ARG PYTHON_BASE_IMAGE
ARG UV_BASE_IMAGE
FROM ${PYTHON_BASE_IMAGE} AS python-base
FROM ${UV_BASE_IMAGE} AS uv-binary
FROM python-base AS patched-python

COPY deploy/install_system_packages.py /system-package-installer.py
COPY deploy/system-packages.lock.json /system-packages.lock.json
RUN --mount=type=bind,from=backend-dependencies,source=system,target=/system-input --network=none \
    python -I -B /system-package-installer.py --lock /system-packages.lock.json \
        --input-root /system-input --profile alpine \
    && rm /system-package-installer.py /system-packages.lock.json

FROM patched-python AS builder

COPY --from=uv-binary /uv /uvx /bin/

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV UV_COMPILE_BYTECODE=0
ENV UV_LINK_MODE=copy
ENV PATH="/app/.venv/bin:${PATH}"

WORKDIR /app

COPY pyproject.toml uv.lock PACKAGE.md LICENSE ./
# 宿主构建入口只投递已核验的 Alpine/musl 后端依赖与构建后端 wheel；内容清单进入 BuildKit 缓存身份。
COPY --from=backend-dependencies / /build-input/
# 用锁定 uv 自身导出原依赖及 hashes，不让锁内 URL 触发联网，也不提前安装项目。
RUN --network=none uv export --locked --no-dev --no-default-groups --no-sources --no-emit-project \
        --extra=knowledge-base-import-build \
        --no-header --no-annotate --format requirements-txt --output-file /build-input/requirements.txt --offline \
    && uv venv --offline --no-python-downloads /app/.venv \
    && uv pip sync --offline --no-python-downloads --no-index --require-hashes --only-binary :all: \
        --find-links /build-input/wheels --python /app/.venv/bin/python /build-input/requirements.txt \
    && python -B -m compileall -q -f --invalidation-mode checked-hash /app/.venv/lib

# 正式项目在依赖层之后以原 build-system 精确版本的 uv-build 离线隔离构建。
# 非 editable 安装把 repository-layout 登记的生产包构建为单一 distribution；同一绝对 venv 路径会原样复制到
# runtime stage，避免 console-script shebang 漂移。
COPY src ./src
RUN --network=none uv pip install --offline --no-python-downloads --no-index --no-deps --no-sources \
    --find-links /build-input/wheels --python /app/.venv/bin/python .

# builder 可读取完整运维源码，但只把合同入口的静态 import 闭包交给 runtime stage。
COPY scripts ./scripts
COPY deploy/backend-runtime-modules.json /app/deploy/backend-runtime-modules.json
COPY deploy/operations-runtime-modules.json /app/deploy/operations-runtime-modules.json
RUN --network=none python -m scripts.operations.runtime.backend_runtime_source \
    --repository-root /app \
    --contract /app/deploy/backend-runtime-modules.json \
    --output /app/backend-runtime-source \
    && python -m scripts.operations.runtime.backend_runtime_source \
    --repository-root /app \
    --contract /app/deploy/operations-runtime-modules.json \
    --output /app/operations-runtime-source

FROM patched-python AS runtime-base

# 短生命周期 Schema worker 在只读根上复用标准库与依赖的 checked-hash 字节码，
# 避免每次隔离校验重新编译源码；项目包和角色脚本仍保持原 RECORD/manifest 文件闭集。
RUN --network=none python -B -m compileall -q -f --invalidation-mode checked-hash /usr/local/lib

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV PATH="/app/.venv/bin:${PATH}"

WORKDIR /app

ARG APP_BUILD_COMMIT
ARG APP_BUILD_TIME
ARG APP_BUILD_RECIPE_DIGEST

LABEL org.opencontainers.image.revision="${APP_BUILD_COMMIT}"
LABEL org.opencontainers.image.created="${APP_BUILD_TIME}"
LABEL com.lyraflock.image.recipe-digest="${APP_BUILD_RECIPE_DIGEST}"

ENV LYRAFLOCK_AI_BUILD_COMMIT="${APP_BUILD_COMMIT}"
ENV LYRAFLOCK_AI_BUILD_TIME="${APP_BUILD_TIME}"

COPY --from=builder --chown=10001:10001 /app/.venv /app/.venv

# 两种交付角色只共享正式 distribution 与数值 UID/GID 身份，不共享任一角色脚本、启动器或运行清单。
# 角色源码必须在各自 sibling stage 中从对应静态 import 闭包独立复制。

FROM runtime-base AS backend-runtime

LABEL com.lyraflock.image.role="backend"

COPY --from=builder --chown=10001:10001 /app/backend-runtime-source/scripts /app/scripts
COPY --from=builder --chown=10001:10001 /app/backend-runtime-source/manifest.json /tmp/backend-runtime-source-manifest.json
COPY --chown=10001:10001 --chmod=0644 start.py /app/start.py

USER 10001:10001

# 在镜像构建期以常驻运行身份只读验证 wheel RECORD、正式包闭集及 scripts 普通文件闭集；
# 项目代码只在最终镜像的只读根容器 smoke 中导入，避免顶层 I/O 污染已验证构建层。
RUN --network=none python -m app.filesystem.runtime_source_verifier --source-root /app/scripts --manifest /tmp/backend-runtime-source-manifest.json \
    && rm -f /tmp/backend-runtime-source-manifest.json

# 运维目标与 backend 复用同一 BuildKit DAG 和 runtime-base，但不继承 backend 文件层；否则 Docker
# 目录 COPY 的合并语义会把 backend-only 脚本和启动器留在 operations 最终文件面。
# 它不属于 Compose 服务，不暴露端口，也不得作为常驻容器运行。
FROM runtime-base AS operations-runtime

ARG APP_BACKEND_IMAGE_ID

LABEL com.lyraflock.image.role="operations"
LABEL com.lyraflock.image.backend-id="${APP_BACKEND_IMAGE_ID}"

# operations target 独立设置运维控制面的镜像配置与运行入口。
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV PATH="/app/.venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
WORKDIR /app

# 运维脚本由角色入口的静态 import 闭包生成，提供配置预检、卷初始化与 TLS 边缘探针。
# 控制面为 root 容器设置只读根和精确 bind mount，清空 capabilities 后按入口授予必要权限。
# 配置预检和卷初始化禁网；TLS 探针共享已登记 gateway 的网络命名空间。
# Workbench、文档和治理脚本不入制品。
USER 0:0
COPY --from=builder --chown=0:0 /app/operations-runtime-source/scripts /app/scripts
COPY --from=builder --chown=0:0 /app/operations-runtime-source/manifest.json /tmp/operations-runtime-source-manifest.json
COPY --chown=0:0 --chmod=u=rw,go=r deploy/runtime-policy.json /app/deploy/runtime-policy.json

RUN --network=none python -m app.filesystem.runtime_source_verifier --source-root /app/scripts --manifest /tmp/operations-runtime-source-manifest.json \
    && rm -f /tmp/operations-runtime-source-manifest.json

ENTRYPOINT ["python"]
CMD ["-m", "scripts.operations.runtime.config_preflight", "--help"]
