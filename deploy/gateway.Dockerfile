# 构建锁定 Caddy 的非特权网关镜像；常驻进程与网络入口只由 Compose 运行规格定义。
ARG GO_BUILDER_IMAGE
ARG GATEWAY_RUNTIME_IMAGE
FROM ${GO_BUILDER_IMAGE} AS caddy-build

ENV CGO_ENABLED=0
ENV GOTOOLCHAIN=local
ENV GOSUMDB="sum.golang.org file:///source-input/cache/download/sumdb/sum.golang.org"
ENV GOPROXY=file:///source-input/cache/download

# 可选代理只承载经部署预检确认不含凭据、query 或 fragment 的单一模块仓库 URL。
# 默认经已锁原生缓存的文件代理读取模块、版本和签名校验和证据；缺件失败，官方公钥固定开启。
# 只有资产准备显式给出代理时才允许联网补件；正式离线构建另由执行器禁止网络。
# 官方校验先认证锁定模块；项目 Go 锁负责依赖安全升级，入口仍复制自该官方原件。
# Caddy 保持版本化依赖身份；不在其源码根构建 (devel)，也不以 ldflags 改写版本。
ARG GO_MODULE_PROXY_URL
ARG CADDY_VERSION

COPY deploy/gateway/go.mod deploy/gateway/go.sum /build-module/

RUN --mount=type=bind,from=source-dependencies,target=/source-input \
    --mount=type=cache,target=/root/.cache/go-build \
    if [ -n "${GO_MODULE_PROXY_URL}" ]; then export GOPROXY="${GO_MODULE_PROXY_URL}" GOSUMDB=sum.golang.org; fi; \
    test -n "${CADDY_VERSION}" \
    && go mod download github.com/caddyserver/caddy/v2@v${CADDY_VERSION} \
    && module_dir="$(go list -m -f '{{.Dir}}' github.com/caddyserver/caddy/v2@v${CADDY_VERSION})" \
    && test -n "$module_dir" \
    && cp "$module_dir/cmd/caddy/main.go" /build-module/ \
    && cd /build-module \
    && test "$(go list -m -f '{{.Version}}' github.com/caddyserver/caddy/v2)" = "v${CADDY_VERSION}" \
    && go build -mod=readonly -o /go/bin/caddy .

FROM ${GATEWAY_RUNTIME_IMAGE} AS gateway-runtime

ARG APP_BUILD_COMMIT
ARG APP_BUILD_TIME
ARG APP_BUILD_RECIPE_DIGEST

LABEL org.opencontainers.image.revision="${APP_BUILD_COMMIT}"
LABEL org.opencontainers.image.created="${APP_BUILD_TIME}"
LABEL com.lyraflock.image.role="gateway"
LABEL com.lyraflock.image.recipe-digest="${APP_BUILD_RECIPE_DIGEST}"

RUN mkdir -p /run/lyraflock-ai-edge-tls \
    && chown 10001:10001 /run/lyraflock-ai-edge-tls

COPY --from=caddy-build /go/bin/caddy /usr/bin/caddy
COPY --from=caddy-build /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/ca-certificates.crt
# 嵌套单文件 COPY 使用 symbolic mode：叶文件权限保持精确，缺失父目录由锁定 frontend 以 0755 建立。
COPY --chown=10001:10001 --chmod=u=rw,go=r deploy/Caddyfile /etc/caddy/Caddyfile
COPY --chown=10001:10001 --chmod=u=rwx,go=rx deploy/gateway-entrypoint.sh /usr/local/bin/gateway-entrypoint.sh

USER 10001:10001
