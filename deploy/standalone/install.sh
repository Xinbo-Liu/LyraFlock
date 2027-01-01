#!/usr/bin/env bash
# 单机首装入口模板。冻结时写入发行身份，下载验签后交给 Compose 和 setup。
set -euo pipefail
umask 077

fail() { printf '%s\n' "$*" >&2; exit 1; }
repo='@@REPO@@'
tag='@@TAG@@'
commit='@@COMMIT@@'
[[ $# == 0 && $tag == v* ]] || fail '请从可信的 GitHub Release 复制完整安装命令。'
url=https://github.com/$repo/releases/download/$tag
cd -P .
dest=$PWD/lyraflock
port=${LYFK_PORT-8443}

[[ -t 0 && -t 1 ]] || fail '请在交互式 Bash 终端运行，勿将脚本通过管道送入 Bash。'
[[ ! -e $dest && ! -L $dest ]] || fail "已存在 $dest，未覆盖或启动。请在原目录按同版手册核对安装状态。"
# 在创建暂存目录前检查隐藏文件，避免嵌套安装或引入其他项目的 .env。
shopt -s dotglob nullglob
[[ -r . && -w . ]] || fail '安装目录须可读写。'
entries=(./*)
(( ${#entries[@]} == 0 )) || fail '请在空目录中首次安装。已有实例请按同版手册维护。'
[[ $(uname -sm) == 'Linux x86_64' ]] || fail '仅支持 Linux amd64。'
[[ $port =~ ^[1-9][0-9]{3,4}$ ]] && (( port >= 1024 && port <= 65535 )) ||
    fail 'LYFK_PORT 必须是 1024 至 65535 的十进制端口。'
for cmd in curl gh docker jq sha256sum ss awk grep sort mktemp; do
    command -v "$cmd" >/dev/null || fail "缺少 $cmd，请先安装。"
done
version=$(gh --version | awk 'NR==1 {print $3}')
[[ $version =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] && printf '%s\n' 2.102.0 "$version" | sort -VC ||
    fail '请使用 GitHub CLI 2.102.0 或更高稳定版。'
[[ -z ${!COMPOSE_*} ]] || fail '请在未设置 COMPOSE_* 变量的终端执行，避免复用其他项目的配置。'
endpoint=$(docker context inspect --format '{{.Endpoints.docker.Host}}')
[[ $endpoint == unix:///* && ${DOCKER_HOST-$endpoint} == "$endpoint" ]] ||
    fail '请使用本机 Docker Unix 套接字，并检查 DOCKER_HOST 与当前上下文是否一致。'
# 只在安装进程内固定已检查的端点，后续 Docker 命令不再跟随默认上下文切换。
unset DOCKER_CONTEXT
export DOCKER_HOST="$endpoint"
docker compose version
docker info --format '{{.OSType}}/{{.Architecture}}' | grep -Ex 'linux/(x86_64|amd64)' ||
    fail '请确认本机 Linux amd64 Docker 引擎可用。'

# 先验证签名及身份，再按固定文件名逐一取摘要。不能将未经筛选的远端清单交给 sha256sum。
stage=$(mktemp -d "$PWD/.lyraflock.XXXXXXXX")
trap 'rm -rf -- "$stage"' EXIT
fetch() {
    curl -q --proto '=https' -fsSL --connect-timeout 15 --max-time 180 --retry 2 --max-filesize 8388608 \
        -o "$stage/$1" "$url/$1" || fail "下载 $tag 的 $1 失败，请检查网络后重试。"
}
verify() {
    local digest
    digest=$(awk -v name="$1" '$2==name {print $1}' "$stage/SHA256SUMS")
    [[ $digest =~ ^[0-9a-f]{64}$ && $(sha256sum < "$2") == "$digest  -" ]] ||
        fail "$1 不在同一批发行清单中或校验失败。"
}
fetch SHA256SUMS
fetch SHA256SUMS.jsonl
GH_HOST=github.com gh attestation verify "$stage/SHA256SUMS" --bundle "$stage/SHA256SUMS.jsonl" \
    --repo "$repo" --signer-workflow "$repo/.github/workflows/release-workbench.yml" \
    --source-digest "$commit" --source-ref "refs/tags/$tag" --deny-self-hosted-runners ||
    fail '发行清单未通过来源验证，请核对版本、签名及验签网络。'
verify install.sh "$0"
for name in release-manifest.json compose.yaml maintain.sh workbench-guide.md; do
    fetch "$name"
    verify "$name" "$stage/$name"
done
jq -e --arg repo "$repo" --arg tag "$tag" --arg commit "$commit" '
    .schema == "lyraflockWorkbenchRelease/v1" and .repository == $repo and .platform == "linux/amd64"
    and .tag == $tag and .commit == $commit' "$stage/release-manifest.json" >/dev/null ||
    fail '发行清单中的仓库、版本、提交或平台不符。'

# 不同目录同时安装也不能共用卷。保留项目名，后续直接使用标准 Compose 命令。
suffix=${stage##*.}
project=lyraflock-${suffix,,}
printf 'COMPOSE_PROJECT_NAME=%s\nLYFK_PORT=%s\n' "$project" "$port" > "$stage/.env"
config=$(cd -- "$stage" && docker compose config --format json)
[[ $(jq -er .name <<< "$config") == "$project" ]] || fail 'Compose 未加载安装目录中的项目名。'
listeners=$(ss -H -ltn "sport = :$port")
[[ -z $listeners ]] || fail "端口 $port 已占用。请设置空闲的 LYFK_PORT 后重试。"
# 禁用 userland proxy 时，已发布的 Docker 端口可以没有宿主监听进程。
running=$(docker ps -q)
if [[ -n $running ]]; then
    mapfile -t ids <<< "$running"
    ports=$(docker inspect --type container --format '{{json .NetworkSettings.Ports}}' "${ids[@]}")
    # 无映射的端口表可以是 null。只比较实际发布的 TCP 端口。
    jq -es --arg port "$port" 'all(.[] | select(. != null) | to_entries[] | select(.key | endswith("/tcp")) | .value[]?;
        .HostPort != $port or ((.HostIp // "") | IN("", "0.0.0.0", "127.0.0.1", "::") | not))' \
        <<< "$ports" >/dev/null || fail "请核对 Docker 已发布的端口，确保 $port 空闲。"
fi
filter="label=com.docker.compose.project=$project"
containers=$(docker ps -aq --filter "$filter")
[[ -z $containers ]] || fail "Docker 项目 $project 已有容器，未改动。"
for kind in volume network; do
    owned=$(docker "$kind" ls -q --filter "$filter")
    existing=$(docker "$kind" ls --format '{{.Name}}')
    names=$(jq -er --arg key "${kind}s" '.[$key][].name' <<< "$config")
    [[ -z $owned ]] || fail "Docker 项目 $project 已有 $kind，未改动。"
    while read -r name; do
        if grep -Fxq -- "$name" <<< "$existing"; then fail "已存在 $kind $name，未改动。"; fi
    done <<< "$names"
done

# 原子交付文件后绝不自动清卷或覆盖。数据库和管理员的中断恢复只由原版 setup 负责。
mv -Tn -- "$stage" "$dest"
[[ ! -d $stage ]] || fail "安装目录 $dest 已被占用。"
trap - EXIT
cd -- "$dest"
printf '安装目录  %s\nCompose 项目  %s\n' "$PWD" "$project"
trap 'echo "安装未完成。保留本目录和卷，按 workbench-guide.md 核对后在原目录继续。" >&2' ERR
docker compose run --rm setup
docker compose up -d --wait
docker compose ps -a
# 拉取和启动日志可能多屏，最后由现有状态命令显示已登记的地址、证书和模型状态。
docker compose run --rm --no-deps setup status
printf '工作台已就绪。请按上方地址访问，核对站点证书指纹后以 admin 登录。\n'
printf '远程访问请先在客户端执行 ssh -N -L %s:127.0.0.1:%s 用户@安装主机，再打开同一地址。\n' "$port" "$port"
