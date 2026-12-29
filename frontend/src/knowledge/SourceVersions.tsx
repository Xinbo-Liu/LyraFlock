/** 版本摘要保留期限与正文状态，完整使用依据按需展开；导航由工作区提供。 */
import type { CatalogItem } from '../api/client';
import { UseConfirmationDetails } from '../admin/UseConditions';
import { materialViewerHref } from '../materials/viewerRoute';
import { knowledgeState, sourceVersionNotice, time } from './knowledgeViews';

export function SourceVersions({ items, spaceRef, onAnalysis }: {
  items: CatalogItem<'source_versions'>[]; spaceRef: string; onAnalysis: (item: CatalogItem<'source_versions'>) => void;
}) {
  return items.map(item => {
    const contentAvailable = item.rights_state !== 'expired' && item.content_retention_state === 'retained';
    return <article className="detail-row" key={item.ref}>
      <div className="version-summary">
        <div className="section-title"><h3>{item.version_label}</h3>
          <span className={`source-readiness ${item.rights_state === 'expired' ? 'blocked' : item.rights_state === 'confirmed' ? 'ready' : 'waiting'}`}>{knowledgeState(item.rights_state)}</span></div>
        <dl className="version-facts"><div><dt>创建时间</dt><dd>{time(item.created_at)}</dd></div>
          {(item.rights_state === 'confirmed' || item.rights_expires_at) && <div><dt>权利截止</dt>
            <dd>{item.rights_expires_at === null ? '长期有效' : time(item.rights_expires_at)}</dd></div>}</dl>
        {contentAvailable && <div className="action-row">
          <button className="control" onClick={() => onAnalysis(item)}>查看分析</button>
          <a className="control" href={materialViewerHref({ spaceRef, versionRef: item.source_version_ref })}>查看资料</a>
        </div>}
      </div>
      {item.content_retention_state !== 'retained' && <p>正文保留状态：{knowledgeState(item.content_retention_state)}</p>}
      <details><summary>版本状态说明</summary><p>{sourceVersionNotice(item)}</p></details>
      <UseConfirmationDetails value={item.rights_confirmation} />
    </article>;
  });
}
