/** 资料查看地址只保存资源身份和公开位置；返回地址限于工作台内部路由。 */
import { previewReturnRoute } from '../shared/workspaces';
import { citationPdfPage, citationWorksheet } from '../knowledge/sourceLocation';
export type MaterialTarget = {
  spaceRef: string; versionRef: string; node?: number; page?: number; sheet?: string;
  row?: number; wordText?: boolean; wordDigest?: string; knowledgeVersionRef?: string; fromCitation?: boolean; returnTo?: string;
};

export function materialViewerHref(target: MaterialTarget): string {
  const query = new URLSearchParams({ space_ref: target.spaceRef, source_version_ref: target.versionRef });
  for (const name of ['node', 'page', 'sheet', 'row'] as const) {
    if (target[name] !== undefined) query.set(name, String(target[name]));
  }
  if (target.fromCitation) query.set('citation', '1');
  if (target.node && target.wordText) {
    query.set('word_text', '1');
    if (target.wordDigest) query.set('word_digest', target.wordDigest);
  }
  if (target.knowledgeVersionRef) query.set('knowledge_version_ref', target.knowledgeVersionRef);
  const returnTo = previewReturnRoute(target.returnTo ?? window.location.hash);
  if (returnTo) query.set('return_to', returnTo);
  return `#/preview?${query}`;
}

export function materialTarget(query: URLSearchParams): MaterialTarget | undefined {
  const spaceRef = query.get('space_ref'), versionRef = query.get('source_version_ref');
  if (!spaceRef || !versionRef) return undefined;
  const positive = (name: string) => {
    const value = Number(query.get(name));
    return Number.isSafeInteger(value) && value > 0 ? value : undefined;
  };
  const returnTo = query.get('return_to') ?? '';
  return { spaceRef, versionRef, node: positive('node'), page: positive('page'), row: positive('row'),
    sheet: query.get('sheet') ?? undefined, fromCitation: query.get('citation') === '1',
    wordText: query.get('word_text') === '1',
    wordDigest: /^sha256:[a-f0-9]{64}$/.test(query.get('word_digest') ?? '') ? query.get('word_digest')! : undefined,
    knowledgeVersionRef: query.get('knowledge_version_ref') ?? undefined,
    returnTo: previewReturnRoute(returnTo) ?? '#/materials' };
}

export function citationTarget(spaceRef: string, versionRef: string, locator: string,
  reading?: { knowledge_version_ref?: string | null },
  evidence?: { quote?: string | null; content_digest?: string | null; sheet?: string | null; row?: number | null }): MaterialTarget {
  const target: MaterialTarget = { spaceRef, versionRef, fromCitation: true,
    ...(reading?.knowledge_version_ref ? { knowledgeVersionRef: reading.knowledge_version_ref } : {}),
    ...(evidence?.sheet ? { sheet: evidence.sheet } : {}), ...(evidence?.row ? { row: evidence.row } : {}) };
  try {
    const value = JSON.parse(locator);
    if (value && typeof value === 'object') {
      if (value.locator_kind === 'canonical_node' && Number.isSafeInteger(value.node_ordinal) && value.node_ordinal > 0) {
        target.node = value.node_ordinal;
        const start = Number(value.byte_range?.start_byte), end = Number(value.byte_range?.end_byte_exclusive);
        target.wordText = Array.isArray(value.node_path) && value.node_path.length === 2 && value.node_path[0] === 'document'
          && /^text-[0-9]+$/.test(value.node_path[1]);
        // 短摘录不能证明整个节点。链接只携带已获准的完整原文摘要，不携带摘录。
        if (target.wordText && Number.isSafeInteger(start) && start >= 0
          && Number.isSafeInteger(end) && evidence?.quote && evidence.content_digest
          && /^sha256:[a-f0-9]{64}$/.test(evidence.content_digest)
          && new TextEncoder().encode(evidence.quote).length === end - start) target.wordDigest = evidence.content_digest;
      }
      const page = citationPdfPage(value);
      if (page !== undefined) target.page = page;
      const worksheet = citationWorksheet(value);
      if (worksheet !== undefined) target.sheet = worksheet;
    }
  } catch { /* 无法解析的文字定位保留在引用说明中，不猜测原文件坐标。 */ }
  return target;
}
