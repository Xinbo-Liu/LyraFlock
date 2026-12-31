#!/bin/bash
# 单机数据库入口。每次启动都核实卷绑定，数据库停止前一直持有进程锁。
set -euo pipefail
umask 077
export LC_ALL=C
locks=/run/lyfk-locks
access=/db-access
fatal() { echo "数据库卷与首装登记不符，请检查本实例卷组，禁止自动重建。" >&2; exit 1; }
[[ "$PGDATA" = /var/lib/postgresql/18/docker && "$PG_MAJOR" = 18 ]] || fatal
exec 9<"$locks/database.lock"
flock -n -x 9 || fatal
[[ ! -e "$locks/maintenance.pending" ]] || fatal
identity=$(cat "$access/instance")
[[ "$identity" =~ ^lf-[a-f0-9]{24}$ ]] || fatal
[[ "$(cat "$locks/instance")" = "$identity" ]] || fatal
[[ "$(cat /var/lib/postgresql/capacity/instance)" = "$identity" ]] || fatal
[[ ! -L "$PGDATA" && ! -L /var/lib/postgresql/18 ]] || fatal

if [[ ! -e "$locks/cluster" ]]; then
    # 首装许可仅能消费一次。即使 initdb 中断也不能自动接管残留文件。
    [[ ! -e "$PGDATA" && ! -e "$locks/initializing" && ! -e "$access/installed" ]] || fatal
    ( set -C; echo "$identity" >"$locks/initializing" )
    sync -f "$locks"
    install -d -o postgres -g postgres -m 0700 /var/lib/postgresql/18 "$PGDATA"
    # 由父进程打开只读凭据，再由 postgres 创建管道，initdb 可以本身份重新打开 /dev/stdin。
    gosu postgres /bin/bash -euo pipefail -c '
        cat | initdb -D "$PGDATA" --encoding=UTF8 --locale=C.UTF-8 \
            --username=postgres --pwfile=/dev/stdin --auth-local=peer --auth-host=scram-sha-256 --no-instructions
    ' < "$access/owner"
    pg_controldata "$PGDATA" | awk '/^Database system identifier:/ {print $NF}' > "$locks/cluster.new"
    chmod 0444 "$locks/cluster.new"
    mv "$locks/cluster.new" "$locks/cluster"
    sync -f "$locks"
fi

[[ "$(cat "$PGDATA/PG_VERSION")" = 18 ]] || fatal
actual=$(pg_controldata "$PGDATA" | awk '/^Database system identifier:/ {print $NF}')
[[ "$actual" =~ ^[1-9][0-9]+$ && "$actual" = "$(cat "$locks/cluster")" ]] || fatal
if [[ -e "$access/installed" ]]; then
    [[ "$actual" = "$(cat "$access/installed")" ]] || fatal
fi

# 父进程保留 flock，数据库本身始终使用 postgres 身份。
gosu postgres postgres -D "$PGDATA" -c 'listen_addresses=*' \
    -c "hba_file=$access/pg_hba.conf" -c ssl=on \
    -c "ssl_cert_file=$access/server.crt" -c "ssl_key_file=$access/server.key" \
    -c log_min_error_statement=panic -c log_statement=none &
child=$!
trap 'kill -INT "$child" 2>/dev/null || true' TERM INT
while true; do
    code=0
    wait "$child" || code=$?
    kill -0 "$child" 2>/dev/null || exit "$code"
done
