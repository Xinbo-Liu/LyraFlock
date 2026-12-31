# 仅构建 Linux amd64 单机工作台和一次性初始化工具。两个目标共享同一份安装好的项目。
ARG PYTHON_BASE_IMAGE
ARG UV_BASE_IMAGE
ARG POSTGRES_BASE_IMAGE
FROM ${POSTGRES_BASE_IMAGE} AS pg-tools
# 停库校验使用与数据库完全相同的 pg_controldata，私有动态加载器避免混用 glibc 和 musl。
RUN --network=none set -eu; \
    test "$PG_MAJOR" = 18; \
    mkdir -p /check/bin /check/lib; \
    cp "$(command -v pg_controldata)" /check/bin/pg_controldata.bin; \
    ldd /check/bin/pg_controldata.bin | awk '$3 ~ /^\// {print $3} $1 ~ /^\// {print $1}' \
      | xargs -r -I '{}' cp -L '{}' /check/lib/; \
    printf '%s\n' '#!/bin/sh' \
      'exec /app/postgres/lib/ld-linux-x86-64.so.2 --library-path /app/postgres/lib /app/postgres/bin/pg_controldata.bin "$@"' \
      > /check/bin/pg_controldata; \
    chmod 0555 /check/bin/pg_controldata; \
    cp -r /usr/share/doc/libc6 /check/libc6-doc; \
    cp /usr/share/doc/postgresql-18/copyright /check/postgresql-copyright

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
COPY --from=uv-binary /uv /bin/uv
WORKDIR /app
ENV UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
COPY pyproject.toml uv.lock PACKAGE.md LICENSE ./
# 只安装基础依赖。构建后端和所有运行 wheel 均来自宿主核验过的只读目录。
RUN --network=none --mount=type=bind,from=backend-dependencies,source=wheels,target=/wheels \
    uv export --locked --offline --no-dev --no-default-groups --no-sources --no-emit-project \
        --no-header --no-annotate --format requirements-txt --output-file /requirements.txt \
    && uv venv --offline /app/.venv \
    && uv pip sync --offline --no-index --require-hashes --only-binary :all: \
        --find-links /wheels --python /app/.venv/bin/python /requirements.txt
COPY src ./src
RUN --network=none --mount=type=bind,from=backend-dependencies,source=wheels,target=/wheels \
    uv pip install --offline --no-index --no-deps --no-sources --find-links /wheels \
        --python /app/.venv/bin/python .

FROM patched-python AS workbench-base
WORKDIR /app
ARG SOURCE_COMMIT
ARG BUILD_TIME
LABEL org.opencontainers.image.revision="${SOURCE_COMMIT}" org.opencontainers.image.created="${BUILD_TIME}"
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PATH="/app/.venv/bin:${PATH}" \
    LYRAFLOCK_AI_BUILD_COMMIT="${SOURCE_COMMIT}" LYRAFLOCK_AI_BUILD_TIME="${BUILD_TIME}"
COPY --from=builder /app/.venv /app/.venv
COPY LICENSE THIRD_PARTY_NOTICES.md /app/

FROM workbench-base AS setup
LABEL com.lyraflock.image.role="workbench-setup"
COPY --from=pg-tools /check /app/postgres
COPY --from=setup-scripts /scripts /app/scripts
COPY --from=setup-scripts /manifest.json /tmp/setup-manifest.json
COPY --chown=0:0 --chmod=0555 scripts/operations/workbench_compose/guard.sh /app/guard.sh
RUN --network=none /app/postgres/bin/pg_controldata --version | grep -E '^pg_controldata \(PostgreSQL\) 18\.' \
    && python -B -m app.filesystem.runtime_source_verifier \
        --source-root /app/scripts --manifest /tmp/setup-manifest.json \
    && rm /tmp/setup-manifest.json
ENTRYPOINT ["python", "-B", "-m", "scripts.operations.workbench_compose.setup"]

FROM workbench-base AS workbench
LABEL com.lyraflock.image.role="workbench"
COPY --from=workbench-frontend --chown=0:0 --chmod=u=rwX,go=rX /site/ /app/workbench-site/
USER 10001:10001
ENTRYPOINT ["python", "-B", "-m", "lyraflock_server.oci.standalone"]
