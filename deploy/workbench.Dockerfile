# 工作台直接消费同一发布的正式运行镜像。部署层用已核验的 OCI 摘要绑定 BACKEND_IMAGE。
ARG BACKEND_IMAGE
FROM ${BACKEND_IMAGE} AS workbench-application

USER 0:0
ARG SOURCE_COMMIT
RUN --network=none test -n "$SOURCE_COMMIT" && test "$SOURCE_COMMIT" = "$LYRAFLOCK_AI_BUILD_COMMIT" \
    && mkdir -m 0700 /run/lyraflock-engine

COPY --chown=0:0 --chmod=0555 deploy/oci-content-broker /usr/local/libexec/lyraflock-oci-content-broker

USER 10001:10001
WORKDIR /app

FROM workbench-application AS workbench-bootstrap
LABEL com.lyraflock.image.role="workbench-bootstrap"
ENTRYPOINT ["python", "-B", "-m", "lyraflock_server.oci.bootstrap"]

# 从同一提交取得校验器，只向运行阶段复制通过逐文件校验的前端。
FROM workbench-application AS workbench-verification
WORKDIR /verify
COPY --chown=0:0 --chmod=u=rwX,go=rX scripts/__init__.py /verify/scripts/
COPY --chown=0:0 --chmod=u=rwX,go=rX scripts/common/__init__.py scripts/common/frontend_artifact.py \
    scripts/common/candidate_wheel.py scripts/common/stable_file_input.py scripts/common/file_identity.py \
    /verify/scripts/common/
COPY --from=workbench-frontend --chown=0:0 --chmod=u=rwX,go=rX / /verify/frontend/
RUN --network=none python -B - <<'PY'
import os
import re
from pathlib import Path

from scripts.common.frontend_artifact import read_frontend_artifact

revision = os.environ["LYRAFLOCK_AI_BUILD_COMMIT"]
if not re.fullmatch("[0-9a-f]{40}", revision):
    raise SystemExit("invalid source revision")
artifact = read_frontend_artifact(
    Path("/verify/frontend"), expected_source_commit=revision, files_subdirectory="site",
)
print(artifact.artifact_digest)
PY

FROM workbench-application AS workbench-runtime
LABEL com.lyraflock.image.role="workbench"
COPY --from=workbench-verification --chown=0:0 --chmod=u=rwX,go=rX /verify/frontend/site/ /app/workbench-site/
ENTRYPOINT ["python", "-B", "-m", "lyraflock_server.oci.web"]
