# 由 workbench_ci.sh 的 publish 分支加载。按产品标签查找唯一草稿，上传中断只补缺件。
endpoint="repos/$repo/releases"
notes="LyraFlock $tag · Linux amd64

[下载与验签步骤](https://github.com/$repo/blob/$commit/release/README.md#download-workbench) · [安装与维护手册](https://github.com/$repo/releases/download/$tag/workbench-guide.md)

本版本支持全新安装。迁移限同一 Docker 引擎、同一版本，须保留原容器和停机后未改变的原卷组。请勿用于灾难恢复、历史回滚或覆盖升级。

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
