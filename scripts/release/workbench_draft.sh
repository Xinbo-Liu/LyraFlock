# 由 workbench_ci.sh 的 publish 分支加载。按产品标签查找唯一草稿，上传中断只补缺件。
endpoint="repos/$repo/releases"
# 发行身份已冻结在脚本内。用验签清单的摘要先校验下载的原始字节，保留终端给 setup。
install_hash=$(awk '$2 == "install.sh" { print $1 }' "$files/SHA256SUMS")
[[ "$install_hash" =~ ^[0-9a-f]{64}$ ]]
notes="LyraFlock $tag · Linux amd64

### 一条命令安装单机工作台

请先准备本机 Docker Engine、Compose、curl、gh 2.102.0 或更新稳定版、jq、ss、awk、grep 和 GNU coreutils。在仅本人可写的空目录中打开 Bash，复制执行整行命令，按提示两次输入管理员口令。无需下载源码、预拉取镜像或填写版本号。

\`\`\`bash
(f=\$(mktemp) && trap 'rm -f -- \"\$f\"' EXIT && \
curl -qfsSL --proto =https -m120 --max-filesize 128K -o \"\$f\" https://github.com/$repo/releases/download/$tag/install.sh && \
sha256sum --strict -c <<<\"$install_hash  \$f\" && bash \"\$f\")
\`\`\`

服务健康后，在安装主机打开终端显示的地址，核对站点证书指纹并以 admin 登录。远程访问请先按提示建立 SSH 转发。保留 lyraflock 目录和其中的 .env，在该目录中维护实例和接入模型。

[版本说明](https://github.com/$repo/blob/$commit/CHANGELOG.md) · [下载与验签步骤](https://github.com/$repo/blob/$commit/release/README.md#download-workbench) · [安装与维护手册](https://github.com/$repo/releases/download/$tag/workbench-guide.md)

本版本支持全新安装。迁移限同一 Docker 引擎、同一版本，须保留原容器和停机后未改变的原卷组。请勿用于灾难恢复、历史回滚或覆盖升级。

部署前请查看[本版运行时风险](https://github.com/$repo/blob/$commit/CHANGELOG.md#安装与维护)和随附的镜像物料清单。固定的 Python 版本可能缺少后续补丁中的安全修复。

源码提交 $commit

SHA256SUMS 的 SHA-256 $CHECKSUMS"
release=$(gh api --paginate --slurp "$endpoint?per_page=100" | jq -ce --arg tag "$tag" \
    '[.[][] | select(.tag_name == $tag)] | if length > 1 then error("duplicate release") else .[0] // {} end')
if [[ "$release" == '{}' ]]; then
    release=$(gh api -X POST "$endpoint" -f tag_name="$tag" -f target_commitish="$commit" \
        -f name="LyraFlock $tag" -f body="$notes" -F draft=true)
fi
jq -e --arg notes "$notes" --arg tag "$tag" \
    '(.body | gsub("\r\n"; "\n")) == $notes and .tag_name == $tag and .author.login == "github-actions[bot]"' <<< "$release"
id=$(jq -er .id <<< "$release")
draft=$(jq -r .draft <<< "$release")
listing() { gh api --paginate --slurp "$endpoint/$id/assets?per_page=100" | jq -ce 'add // []'; }
members=$(listing)
while read -r name; do
    [[ "$name" =~ ^[A-Za-z0-9][A-Za-z0-9._-]+$ && -f "$files/$name" ]]
done < <(jq -r '.[].name' <<< "$members")
for file in "$files"/*; do
    name=${file##*/}
    if ! jq -e --arg name "$name" 'any(.[]; .name == $name)' <<< "$members" >/dev/null; then
        [[ "$draft" == true ]]
        curl --proto '=https' -fsS -H "Authorization: Bearer $GH_TOKEN" \
            -H 'Content-Type: application/octet-stream' --data-binary "@$file" \
            "https://uploads.github.com/$endpoint/$id/assets?name=$name" -o /dev/null
    fi
done

# 附件状态、名称全集和下载的实际字节全部匹配后才允许更改草稿状态。
members=$(listing)
local_files=("$files"/*)
jq -e --argjson count "${#local_files[@]}" 'length == $count and all(.[]; .state == "uploaded")' <<< "$members"
for file in "${local_files[@]}"; do
    asset=$(jq -er --arg name "${file##*/}" '.[] | select(.name == $name) | .id' <<< "$members")
    gh api -H 'Accept: application/octet-stream' "$endpoint/assets/$asset" | cmp - "$file"
done
verify_signature
check_tag
if [[ "$draft" == true ]]; then
    prerelease=false
    if [[ "$tag" =~ b[1-9][0-9]*$ ]]; then prerelease=true; fi
    gh api -X PATCH "$endpoint/$id" -F draft=false -F prerelease="$prerelease" -f make_latest=false >/dev/null
fi
gh api "$endpoint/tags/$tag" | jq -e --argjson id "$id" '.id == $id and .draft == false'
