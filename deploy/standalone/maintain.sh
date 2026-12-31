#!/usr/bin/env bash
# Linux 单机工作台的停机备份及同版迁移。数据库校验与归档逻辑均由离线安装工具执行。
set -euo pipefail
umask 077

fail() { printf '%s\n' "$1" >&2; exit 1; }
usage='用法为 bash maintain.sh backup 备份目录 密钥目录，或 bash maintain.sh restore 备份目录 密钥目录 新项目名。'
[[ ($# == 3 && $1 == backup) || ($# == 4 && $1 == restore) ]] || fail "$usage"
[[ -f compose.yaml && ! -L compose.yaml ]] || fail '请在原实例的发行目录执行。'
dc=(docker compose -f compose.yaml)
db=$("${dc[@]}" ps -aq db)
[[ -n $db && $db != *$'\n'* ]] || fail '请保留原项目的数据库容器和卷，核对目录及项目名。'
source_project=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}}' "$db")
[[ $source_project =~ ^[a-z0-9][a-z0-9_-]*$ ]] || fail '无法识别原项目。'
backup=$(realpath -e -- "$2")
keys=$(realpath -e -- "$3")
for dir in "$backup" "$keys"; do
    [[ -d $dir && $dir != *:* && $(stat -c '%u:%a' "$dir") == 0:700 ]] || fail '请使用两个 root 持有、权限为 0700 的独立私有目录。'
done
[[ $backup/ != "$keys/"* && $keys/ != "$backup/"* ]] || fail '密钥目录和备份目录必须分开。'
mounts=(-v "$backup:/backup" -v "$keys:/keys")
for file in compose.yaml release-manifest.json IMAGES SOURCE; do
    if [[ -f $file && ! -L $file ]]; then
        mounts+=(-v "$PWD/$file:/release/$file:ro")
    fi
done
if [[ $1 == backup ]]; then
    [[ ! -e $backup/snapshot.enc && ! -e $backup/manifest.json && ! -e $keys/snapshot.key ]] || fail '请为本次备份选择新的目录。'
    [[ $(docker inspect -f '{{.State.Running}}' "$db") == true ]] || fail '备份前须有可供检查的原实例数据库。'
    "${dc[@]}" stop web
    "${dc[@]}" run --rm -T --no-deps setup inspect
    "${dc[@]}" stop db
    "${dc[@]}" run --rm -T --no-deps "${mounts[@]}" maintenance backup
    echo '备份已完成，原实例保持停止。请分开保管密钥。迁移前不能重新启动原实例。'
else
    target=$4
    [[ $target =~ ^[a-z0-9][a-z0-9_-]*$ && $target != "$source_project" ]] || fail '请指定全新的 Compose 项目名。'
    [[ -z $("${dc[@]}" -p "$target" ps -aq) ]] || fail '目标项目已有容器。'
    for volume in control runtime locks pgdata state db-access; do
        original="${source_project}_$volume"
        [[ $(docker volume inspect -f '{{index .Labels "com.docker.compose.project"}}' "$original") == "$source_project" ]] || fail '原卷组不完整。'
        mounts+=(-v "$original:/source/$volume:ro")
    done
    "${dc[@]}" -p "$target" run --rm -T --no-deps "${mounts[@]}" maintenance restore
    printf '恢复已校验，原实例必须保持停止。请只启动目标实例 docker compose -p %s up -d --wait\n' "$target"
fi
