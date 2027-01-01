#!/usr/bin/env bash
# 仅由工作台发行工作流调用。每个阶段使用独立的 GitHub 托管运行器。
set -euo pipefail
umask 077
run=${RUNNER_TEMP:?}
batch=$run/batch
files=$batch/files
assets=$run/workbench-assets
repo=${GITHUB_REPOSITORY:?}
commit=${GITHUB_SHA:?}
tag=v$(jq -er .release_version release/current.json)
lock=release/supply-chain.lock.json
# 引导器只用系统 Python 标准库。工具和依赖由 assets exec 在子进程中绑定。
bootstrap=(/usr/bin/python3 -I -S -B -c
    'import runpy,sys;root=sys.argv.pop(1);sys.path[:0]=[root,root+"/src"];runpy.run_module(sys.argv.pop(1),run_name="__main__")'
    "$PWD")
asset_cli=("${bootstrap[@]}" scripts.assets)
export DOCKER_CONFIG="$run/workbench-docker"
mkdir -p "$DOCKER_CONFIG"

check_tag() {
    [[ "$repo" == Xinbo-Liu/LyraFlock && "$GITHUB_REF" == "refs/tags/$tag" ]]
    [[ "$(gh api "repos/$repo/commits/$tag" --jq .sha)" == "$commit" ]]
}

materials() {
    "${bootstrap[@]}" scripts.release.workbench_release "$1" "$batch" --tag "$tag" --commit "$commit"
}

check_compose() {
    docker compose -f "$files/compose.yaml" --profile '*' config --format json > "$batch/config.json"
    materials config
}

check_files() {
    [[ "$CHECKSUMS" =~ ^[a-f0-9]{64}$ ]]
    (cd "$files"; echo "$CHECKSUMS  SHA256SUMS" | sha256sum -c -; sha256sum --strict -c SHA256SUMS)
    # 下载或转交时只允许清单原件、清单列出的文件和可选的签名证明。
    (
        cd "$files"
        shopt -s dotglob
        local members=(*) file expected
        expected=$(wc -l < SHA256SUMS)
        if [[ -f SHA256SUMS.jsonl ]]; then expected=$((expected + 1)); fi
        [[ "${#members[@]}" -eq $((expected + 1)) ]]
        for file in "${members[@]}"; do [[ -f "$file" && ! -L "$file" ]]; done
    )
}

verify_signature() {
    gh attestation verify "$files/SHA256SUMS" --bundle "$files/SHA256SUMS.jsonl" \
        --repo "$repo" --signer-workflow "$repo/.github/workflows/release-workbench.yml" \
        --source-digest "$commit" --source-ref "refs/tags/$tag" --deny-self-hosted-runners
}

alpine_input() {
    # 原仓会轮换历史包。只为当前已锁定的 musl-utils 原件提供同路径、同摘要的镜像站。
    local row url path digest size host
    row=$(jq -er '.profiles.alpine.files[] | select(.path | startswith("main/x86_64/musl-utils-"))' \
        deploy/system-packages.lock.json)
    path=$(jq -er .path <<< "$row")
    url=$(jq -er .url <<< "$row")
    size=$(jq -er .size_bytes <<< "$row")
    digest=$(jq -er .sha256 <<< "$row")
    [[ "$path" =~ ^main/x86_64/musl-utils-[0-9.]+-r[0-9]+\.apk$ ]]
    [[ "$url" == https://dl-cdn.alpinelinux.org/alpine/v*/"$path" ]]
    mkdir -p "$run/alpine/main/x86_64"
    for host in dl-cdn.alpinelinux.org mirrors.huaweicloud.com mirrors.aliyun.com; do
        if curl --proto '=https' -fsSL --max-time 40 --max-filesize "$size" \
                "https://$host/${url#https://dl-cdn.alpinelinux.org/}" -o "$run/input.apk" &&
            [[ "$(stat -c %s "$run/input.apk")" == "$size" ]] &&
            echo "$digest  $run/input.apk" | sha256sum --strict -c -; then
            mv "$run/input.apk" "$run/alpine/$path"
            return 0
        fi
    done
    echo "Missing pinned Alpine input: $path" >&2
    return 1
}

scan_secrets() {
    local role=$1 status=0
    shift
    local report="$run/$role.secrets"
    echo "Inspecting $role for secrets"
    trivy image --no-progress --scanners secret --exit-code 42 --format json --output "$report" "$@" || status=$?
    if [[ $status == 0 ]]; then return 0; fi
    # 区分命中与扫描器故障。原始报告可能含凭据，不打印匹配内容，也不归档。
    [[ $status == 42 ]] || return "$status"
    jq -c '.Results[] | .Target as $file | .Secrets[]? | {file: $file, RuleID, StartLine, EndLine}' "$report" >&2
    # 官方 PostgreSQL 自带的 localhost 示例密钥已公开。guard.sh 只使用实例卷中的 server.key。
    # 限定唯一命中并复核同一摘要镜像中的文件原件，镜像更新时不得沿用路径放行。
    [[ $role == postgres && $# == 1 ]] || return 1
    local key=/etc/ssl/private/ssl-cert-snakeoil.key
    local expected=79a26a3ff291e5d9b4fc9825d395215b90dfc21cfbea522754a7476f3f493e4e
    jq -e --arg key "$key" \
        '[.Results[] | .Target as $file | .Secrets[]? | [$file, .RuleID]] == [[$key, "private-key"]]' \
        "$report" > /dev/null || return 1
    echo "$expected  $key" | docker run --pull=never --rm -i --network none --read-only \
        --entrypoint sha256sum "$1" --strict -c -
}

build() {
    mkdir -p "$files" "$batch/review" "$DOCKER_CONFIG/cli-plugins"
    local frontend=(--module backend/development --module frontend/workbench --module toolchain/powershell)
    alpine_input
    "${asset_cli[@]}" prepare --asset-root "$assets" "${frontend[@]}" --module backend/build --module toolchain/buildx \
        --source-group "backend/system-packages=$run/alpine" --allow-download
    "${asset_cli[@]}" exec --asset-root "$assets" "${frontend[@]}" -- pwsh -NoProfile -NonInteractive -Command '
        $ErrorActionPreference = "Stop"
        . ./scripts/common/validation_environment.ps1
        . ./scripts/common/backend_dependencies.ps1
        $arguments = @{
            RepositoryRoot = [string]$PWD
            RequirementsPath = Join-Path $env:RUNNER_TEMP "backend-requirements.txt"
            UvPath = (Get-Command uv -ErrorAction Stop).Path
            PythonPath = $env:UV_PYTHON
            PythonVersion = (Get-Content -Raw release/current.json | ConvertFrom-Json).toolchain_versions.python
            Groups = @("dev")
            CommandRunner = ${function:Invoke-ValidationCommandCore}
        }
        Initialize-BackendDependencies @arguments
        Invoke-ValidationCommandCore "核对供应链锁" @(".venv/bin/python", "-B", "-m", "scripts.release.supply_chain", "--check")
        Invoke-ValidationCommandCore "核对产品版本" @(".venv/bin/python", "-B", "-m", "scripts.release.sync_identity", "--check")
        Set-Location frontend
        Invoke-ValidationCommandCore "安装前端依赖" @("npm", "ci", "--offline", "--ignore-scripts", "--no-audit", "--no-fund")
        Invoke-ValidationCommandCore "检查 OpenAPI 并构建前端" @("npm", "run", "build")
    '
    "${asset_cli[@]}" exec --asset-root "$assets" --module toolchain/buildx -- \
        bash -ec 'install -m 755 "$(command -v docker-buildx)" "$DOCKER_CONFIG/cli-plugins/docker-buildx"'
    local builder="workbench-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"
    docker buildx create --name "$builder" --driver docker-container \
        --driver-opt "image=$(jq -er .deployment_tools.buildkit_image "$lock")"
    trap 'docker buildx rm "workbench-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"' EXIT
    .venv/bin/python -B -m scripts.release.workbench_compose_images --source-commit "$commit" \
        --builder "$builder" --asset-root "$assets" --tag "$tag" --oci-output "$batch/images"
    local pg role
    pg=$(jq -er .container_images.application_postgres "$lock")
    docker pull --platform linux/amd64 "$pg"
    docker run --rm --network none --entrypoint postgres "$pg" --version | grep -E 'PostgreSQL\) 18[.]'
    for role in setup workbench postgres; do
        local scan=(--input "$batch/images/$role")
        if [[ "$role" == postgres ]]; then scan=("$pg"); fi
        scan_secrets "$role" "${scan[@]}"
        echo "Inspecting $role for vulnerabilities and generating SBOM"
        trivy image --no-progress --scanners vuln --format json --output "$batch/review/$role.json" "${scan[@]}"
        trivy image --no-progress --format cyclonedx --output "$files/$role.cdx.json" "${scan[@]}"
    done
    trivy --version > "$batch/review/trivy-version.txt"
    git archive --format=tar.gz --prefix="lyraflock-$tag/" -o "$files/source.tar.gz" "$commit"
    local sum
    sum=$(materials freeze)
    check_compose
    tar -C "$run" -cf "$run/workbench.tar" batch
    {
        echo "batch=workbench-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"
        echo "checksums=$sum"
        echo "archive=$(sha256sum "$run/workbench.tar" | cut -d' ' -f1)"
    } >> "$GITHUB_OUTPUT"
    echo "Candidate $tag, commit $commit, SHA256SUMS digest $sum" >> "$GITHUB_STEP_SUMMARY"
}

registry() {
    check_tag
    gh run download "$GITHUB_RUN_ID" -n "$BATCH" -D "$run/input"
    (cd "$run/input"; echo "$ARCHIVE  workbench.tar" | sha256sum --strict -c -)
    tar -C "$run" -xf "$run/input/workbench.tar"
    materials verify
    check_files
    "${asset_cli[@]}" prepare --asset-root "$assets" --module toolchain/oras --allow-download
    local oras=("${asset_cli[@]}" exec --asset-root "$assets" --module toolchain/oras -- oras)
    printf '%s' "$GH_TOKEN" | "${oras[@]}" login ghcr.io --username "$GITHUB_ACTOR" --password-stdin
    local role ref path digest token code
    local -A refs=() missing=()
    # 同名标签也可能指向多架构索引或 Docker 清单。不能因内容协商失败将其误判为可写。
    local accept='application/vnd.oci.image.manifest.v1+json, application/vnd.oci.image.index.v1+json'
    accept+=', application/vnd.docker.distribution.manifest.v2+json, application/vnd.docker.distribution.manifest.list.v2+json'
    for role in workbench setup; do
        ref=$(jq -er --arg role "$role" '.images[$role].reference' "$files/release-manifest.json")
        refs[$role]=$ref
        digest=${ref##*@}
        path=${ref%@*}
        path=${path#ghcr.io/}
        # 只有明确的仓库/清单不存在才首次写入。鉴权、网络及摘要错误均不得重标。
        token=$(curl --proto '=https' -fsS -u "$GITHUB_ACTOR:$GH_TOKEN" \
            "https://ghcr.io/token?service=ghcr.io&scope=repository:$path:pull,push" | jq -er .token)
        echo "::add-mask::$token"
        code=$(curl --proto '=https' -sS -o "$run/manifest" -w '%{http_code}' \
            -H "Authorization: Bearer $token" -H "Accept: $accept" \
            "https://ghcr.io/v2/$path/manifests/$tag")
        case "$code" in
            200) [[ "sha256:$(sha256sum "$run/manifest" | cut -d' ' -f1)" == "$digest" ]] ;;
            404)
                jq -e '.errors[0].code | . == "MANIFEST_UNKNOWN" or . == "NAME_UNKNOWN"' "$run/manifest"
                missing[$role]=true
                ;;
            *) echo "GHCR manifest query failed ($code)" >&2; exit 1 ;;
        esac
    done
    # 两个包都通过预检后再开始写入，避免第二个包冲突时留下新建的半套版本。
    check_tag
    for role in workbench setup; do
        ref=${refs[$role]}
        digest=${ref##*@}
        path=${ref%@*}
        if [[ ${missing[$role]:-} == true ]]; then
            "${oras[@]}" cp --from-oci-layout "$batch/images/$role@$digest" "$path:$tag"
        fi
        "${oras[@]}" manifest fetch --descriptor "$path:$tag" | jq -e --arg d "$digest" '.digest == $d'
    done
    echo "files=attachments-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT" >> "$GITHUB_OUTPUT"
}

# 在托管运行器预拉取并核验镜像，用标准输入完成无人值守首装。
# 发行页命令的交互、入口验签和无缓存自动拉取另在独立环境验收。
smoke() {
    check_files
    unset GH_TOKEN GITHUB_TOKEN DOCKER_AUTH_CONFIG
    local project="workbench-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"
    local compose=(docker compose -f "$files/compose.yaml" -p "$project")
    check_compose
    local role ref expected
    for role in setup workbench postgres; do
        ref=$(jq -er --arg role "$role" '.images[$role].reference' "$files/release-manifest.json")
        docker pull --platform linux/amd64 "$ref"
        if [[ "$role" != postgres ]]; then
            expected=$(jq -er --arg role "$role" '.images[$role].config' "$files/release-manifest.json")
            [[ "$(docker image inspect --format '{{.Id}}' "$ref")" == "$expected" ]]
        fi
    done
    trap 'docker compose -p "workbench-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT" -f "$files/compose.yaml" --profile "*" down -v' EXIT
    local password
    password=$(openssl rand -hex 32)
    printf '%s\n' "$password" | "${compose[@]}" run --rm -T setup --password-stdin
    "${compose[@]}" up -d --wait --wait-timeout 240
    "${compose[@]}" exec -T web cat /run/lyraflock/site.crt > "$run/site.crt"
    printf '{"username":"admin","password":"%s"}' "$password" | \
        curl --cacert "$run/site.crt" -fsS -H 'Origin: https://127.0.0.1:8443' \
        -H 'Content-Type: application/json' --data-binary @- \
        https://127.0.0.1:8443/business-workbench-api/v1/account/login | jq -e '(.csrf_token | length) > 0'
}

case "$1" in
    identity)
        [[ "$(git rev-parse HEAD)" == "$commit" ]]
        if [[ "$PUBLISH" == true ]]; then
            [[ "$PUBLIC" == true && "$PROTECTED" == true && "$repo" == Xinbo-Liu/LyraFlock ]]
            [[ "$GITHUB_REF" == "refs/tags/$tag" ]]
        fi
        ;;
    build) build ;;
    push) registry ;;
    smoke) smoke ;;
    seal)
        check_files
        cp "$BUNDLE" "$files/SHA256SUMS.jsonl"
        verify_signature
        echo "signed=signed-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT" >> "$GITHUB_OUTPUT"
        echo "bundle=$(sha256sum "$files/SHA256SUMS.jsonl" | cut -d' ' -f1)" >> "$GITHUB_OUTPUT"
        echo "请在独立环境验收本批次并核对 SHA256SUMS 的 SHA-256 值 $CHECKSUMS" >> "$GITHUB_STEP_SUMMARY"
        ;;
    publish)
        [[ -n "$ACCEPTED" && "$ACCEPTED" == "$CHECKSUMS" ]]
        check_tag
        gh run download "$GITHUB_RUN_ID" -n "$SIGNED" -D "$files"
        check_files
        verify_signature
        source scripts/release/workbench_draft.sh
        ;;
    public-check)
        mkdir -p "$files"
        url="https://github.com/$repo/releases/download/$tag"
        fetch() { curl --proto '=https' -fsSL --retry 3 "$url/$1" -o "$files/$1"; }
        fetch SHA256SUMS
        fetch SHA256SUMS.jsonl
        (cd "$files"; echo "$CHECKSUMS  SHA256SUMS" | sha256sum --strict -c -
         echo "$BUNDLE_HASH  SHA256SUMS.jsonl" | sha256sum --strict -c -)
        while read -r hash name; do
            [[ "$name" =~ ^[A-Za-z0-9][A-Za-z0-9._-]+$ && "$hash" =~ ^[a-f0-9]{64}$ ]]
            fetch "$name"
        done < "$files/SHA256SUMS"
        smoke
        ;;
    *) exit 2 ;;
esac
