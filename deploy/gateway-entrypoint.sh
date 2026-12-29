#!/bin/sh
# 校验网关允许的来源 CIDR、清除代理环境后，以原参数启动网关进程；不读取任何 Secret。
set -eu

if [ -z "${EDGE_ALLOWED_SOURCE_CIDRS:-}" ]; then
  echo "[失败] 必须配置 EDGE_ALLOWED_SOURCE_CIDRS" >&2
  exit 1
fi

# Compose 预检要求规范 CIDR 以单空格分隔；这里再次拒绝控制字符、Caddyfile 注入字符和逗号双轨。
invalid_cidr_character_count="$(
  printf '%s' "${EDGE_ALLOWED_SOURCE_CIDRS}" \
    | LC_ALL=C tr -d '0123456789abcdefABCDEF:./ ' \
    | wc -c \
    | tr -d '[:space:]'
)"
if [ "${invalid_cidr_character_count}" -ne 0 ]; then
  echo "[失败] EDGE_ALLOWED_SOURCE_CIDRS 只允许规范 CIDR 和空格分隔" >&2
  exit 1
fi

cidr_count=0
for cidr in ${EDGE_ALLOWED_SOURCE_CIDRS}; do
  cidr_count=$((cidr_count + 1))
  case "${cidr}" in
    "*"|*"/0"|*"/00"|*"/000")
      echo "[失败] EDGE_ALLOWED_SOURCE_CIDRS 不得开放全部来源" >&2
      exit 1
      ;;
  esac
done
if [ "${cidr_count}" -eq 0 ]; then
  echo "[失败] EDGE_ALLOWED_SOURCE_CIDRS 至少包含一个规范 CIDR" >&2
  exit 1
fi

# Caddy 固定 upstream 不得因宿主或引擎注入的代理环境改道。
unset HTTP_PROXY HTTPS_PROXY ALL_PROXY NO_PROXY http_proxy https_proxy all_proxy no_proxy

exec "$@"
