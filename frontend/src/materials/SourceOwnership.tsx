/** 归属来自核心目录；账户名仅作展示，分享范围不代表当前版本已经发布或可以读取。 */
import type { CatalogItem } from '../api/client';

export function SourceOwnership({ source, audience }: {
  source: CatalogItem<'sources'>; audience?: CatalogItem<'space'>['audience_kind'];
}) {
  const owner = source.owner;
  return <span className="source-ownership">
    <span>归属人：{owner ? <>
      {source.owner_display_name ?? '工作台成员'}
      {source.owned && '（本人）'}
      {!source.owner_display_name && <span className="reference"> · {owner.ref}</span>}
    </> : '归属信息不可用'}</span>
    <span>可见范围：{sourceVisibilityLabel(source, audience)}</span>
  </span>;
}

/** 列表摘要与完整归属信息共用核心返回的可见范围，不从文件状态推测。 */
export function sourceVisibilityLabel(source: CatalogItem<'sources'>, audience?: CatalogItem<'space'>['audience_kind']) {
  return source.visibility === 'owner_only' ? (source.owned ? '仅本人和管理员' : '仅归属人和管理员')
    : source.visibility === 'selected' ? '指定成员或部门及管理员'
    : source.visibility === 'space_authenticated' ? (audience === 'platform_public' ? '平台已认证成员' : '整个组织及平台管理员')
    : source.visibility === 'custom' ? '独立访问规则；管理员可见' : '无正文权限';
}
