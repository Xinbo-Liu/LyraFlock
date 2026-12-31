/** 按保存的来源身份解释可读位置，精确核对查询快照的版本、路径与原文字节。 */
import type { TaskResult, ToolResultPage } from '../api/client';

type LocationObject = Record<string, unknown>;
export type Citation = NonNullable<TaskResult['citations']>[number];
export type NumberedCitation = { citation: Citation; number: number };
export type ResultCitationRequest = { citation: Citation; entry: HTMLElement; key: number };
export type ResultCitationTarget = {
  resultRef: string; sourceVersionRef: string; dataPath: (string | number)[];
  byteStart: number; byteEnd: number; contentKind: 'original' | 'summary' | 'table'; queriedAt?: string;
};

export function sourceKind(locator: string): unknown {
  try { return object(JSON.parse(locator))?.locator_kind; }
  catch { return undefined; }
}

export function isResultSource(locator: string): boolean {
  return sourceKind(locator) === 'plugin_result';
}

export function isWebSource(locator: string): boolean {
  try {
    const location = object(JSON.parse(locator));
    return location?.locator_kind === 'plugin_result' && location.plugin_id === 'lyra_web';
  } catch { return false; }
}

/** 查询标题不能指定快照；结果、版本和路径均取已保存的引用身份。 */
export function resultCitationTarget(citation: Citation): ResultCitationTarget | null {
  try {
    const location = object(JSON.parse(citation.locator));
    if (!location || location.locator_kind !== 'plugin_result' || location.result_ref !== citation.source_ref
      || !citation.source_version_ref || !Array.isArray(location.data_path)
      || !location.data_path.every(part => typeof part === 'string'
        || typeof part === 'number' && Number.isSafeInteger(part) && part >= 0)
      || !Number.isSafeInteger(location.byte_start) || !Number.isSafeInteger(location.byte_end)
      || Number(location.byte_start) < 0 || Number(location.byte_end) <= Number(location.byte_start)
      || !['original', 'summary', 'table'].includes(String(location.content_kind))) return null;
    return { resultRef: citation.source_ref, sourceVersionRef: citation.source_version_ref,
      dataPath: location.data_path, byteStart: Number(location.byte_start), byteEnd: Number(location.byte_end),
      contentKind: location.content_kind as ResultCitationTarget['contentKind'],
      queriedAt: typeof location.queried_at === 'string' ? location.queried_at : undefined };
  } catch { return null; }
}

/** 只有原文和完整页的身份及 UTF-8 区间都相符，核对动作才定位到现有正文。 */
export function resultCitationCoversPage(citation: Citation, page: ToolResultPage): boolean {
  const target = resultCitationTarget(citation);
  if (!target || target.contentKind === 'summary' || page.result_ref !== target.resultRef
    || JSON.stringify(page.data_path) !== JSON.stringify(target.dataPath) || !citation.quote
    || new TextEncoder().encode(citation.quote).length !== target.byteEnd - target.byteStart) return false;
  let text: unknown;
  try { text = JSON.parse(page.value_json); } catch { return false; }
  return typeof text === 'string' && text === citation.quote
    && Array.from(text).length === page.end_exclusive - page.start
    && Boolean(page.citations?.some(current => {
      const position = resultCitationTarget(current);
      return position && position.resultRef === target.resultRef && position.sourceVersionRef === target.sourceVersionRef
        && JSON.stringify(position.dataPath) === JSON.stringify(target.dataPath)
        && position.byteStart === target.byteStart && position.byteEnd === target.byteEnd
        && position.contentKind === target.contentKind && current.quote === citation.quote;
    }));
}

export function resultSourceUrl(locator: string): string | null {
  try {
    const location = JSON.parse(locator) as Record<string, unknown>;
    if (location.locator_kind !== 'plugin_result' || typeof location.source_url !== 'string') return null;
    const url = new URL(location.source_url);
    if (location.plugin_id === 'lyra_web' && (url.protocol !== 'https:' || url.port
      || /(?:[?&#;])[^?&#;=]*(?:token|secret|password|credential|api[-_]?key|signature|auth|session|access_key)/iu
        .test(decodeURIComponent(location.source_url)))) return null;
    return ['https:', 'http:'].includes(url.protocol) && !url.username && !url.password
      && ![...url.searchParams.keys()].some(key => /token|secret|password|credential|api[-_]?key|signature|authorization/iu.test(key))
      ? url.href : null;
  } catch { return null; }
}

function object(value: unknown): LocationObject | null {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
    ? value as LocationObject : null;
}

function ordinal(value: unknown): string | null {
  if (typeof value === 'number') return Number.isSafeInteger(value) && value >= 0 ? String(value) : null;
  return typeof value === 'string' && /^(0|[1-9][0-9]{0,19})$/.test(value) ? value : null;
}

function column(value: unknown): string | null {
  if (typeof value !== 'number' || !Number.isSafeInteger(value) || value < 1 || value > 16384) return null;
  let result = '', current = value;
  while (current > 0) {
    current -= 1;
    result = String.fromCharCode(65 + current % 26) + result;
    current = Math.floor(current / 26);
  }
  return result;
}

function embeddedLocation(value: unknown): string | null {
  const origin = object(value);
  if (!origin || typeof origin.part !== 'string' || typeof origin.source_part !== 'string'
    || typeof origin.sheet !== 'string') return null;
  const first = column(origin.column_start), last = column(origin.column_end);
  const start = ordinal(origin.row_start), end = ordinal(origin.row_end), reference = ordinal(origin.reference_ordinal);
  if (!first || !last || !start || !end || !reference) return null;
  // 这里展示原包中的部件身份，既不是宿主路径，也不是独立上传资料。
  return `嵌入工作簿 ${origin.part} · ${origin.sheet} · ${first}${start}:${last}${end}`
    + `（Word ${origin.source_part}，引用位置 ${reference}）`;
}

/** 读取有实际依据的 PDF 物理页码，原文查看器与引用说明使用同一位置。 */
export function citationPdfPage(location: LocationObject): number | undefined {
  const path = location.node_path;
  const visual = visualLocation(location);
  const raw = location.locator_kind === 'attachment' ? location.page
    : location.locator_kind === 'canonical_node' && Array.isArray(path) && (path.length === 4 || visual)
      && path[0] === 'document' && path[1] === 'pdf-page' ? path[2] : undefined;
  const page = Number(ordinal(raw));
  return Number.isSafeInteger(page) && page > 0 ? page : undefined;
}

export type ImageBounds = [number, number, number, number];
export type DocumentImagePosition = { part: string; imagePart: string; bounds?: ImageBounds };

function bounds(value: unknown): ImageBounds | undefined {
  if (!Array.isArray(value) || value.length !== 4 || !value.every(Number.isSafeInteger)) return;
  const [left, top, right, bottom] = value as number[];
  return left >= 0 && top >= 0 && left < right && top < bottom && right <= 1000 && bottom <= 1000
    ? [left, top, right, bottom] : undefined;
}

function visualLocation(location: LocationObject): { path: string[]; method: string; bounds?: ImageBounds } | undefined {
  const path = location.node_path;
  if (location.locator_kind !== 'canonical_node' || !Array.isArray(path) || path.length < 10
    || !path.every(item => typeof item === 'string')) return;
  const tail = path.slice(-9);
  if (!['visual-unit', 'visual-partial'].includes(tail[0]) || !['ocr', 'visual'].includes(tail[2])
    || ![tail[1], tail[4], tail[6], tail[8]].every(value => /^[1-9][0-9]*$/.test(value))
    || !tail[3] || !tail[5]) return;
  return { path: path.slice(0, -9), method: tail[2], bounds: bounds(tail[7].split(',').map(Number)) };
}

/** 工作表仅取原包关系保存的名称，图片序号和图表部件名不用于推算宿主。 */
export function citationWorksheet(location: LocationObject): string | undefined {
  const raw = location.node_path;
  const path = visualLocation(location)?.path ?? (Array.isArray(raw) && raw.at(-1) === 'author-caption' ? raw.slice(0, -1) : raw);
  if (location.locator_kind !== 'canonical_node' || !Array.isArray(path) || path[0] !== 'document'
    || !['picture', 'chart'].includes(path[1]) || path.at(-2) !== 'worksheet'
    || typeof path.at(-1) !== 'string' || !/^[A-Za-z0-9_-]+$/.test(path.at(-1))
    || !(path[1] === 'picture' ? /^anchor-[1-9][0-9]*$/ : /^point-[1-9][0-9]*$/).test(path.at(-3))) return;
  try {
    const encoded = path.at(-1).replace(/-/g, '+').replace(/_/g, '/');
    const name = new TextDecoder('utf-8', { fatal: true }).decode(Uint8Array.from(atob(encoded), value => value.charCodeAt(0)));
    return name || undefined;
  } catch { return; }
}

export function citationEvidenceLabel(locator: string): string {
  try {
    const location = object(JSON.parse(locator));
    const path = location?.locator_kind === 'canonical_node' && Array.isArray(location.node_path) ? location.node_path : undefined;
    const caption = path?.[0] === 'document' && (
      path[1] === 'picture' && path.at(-1) === 'author-caption'
      || path[1] === 'image' && path.length === 6 && path[2] === '1' && path[3] === 'author-caption'
        && path.slice(4).every(value => typeof value === 'string' && /^[1-9][0-9]*$/.test(value)));
    if (location?.method === 'author_caption' || caption) return '作者说明';
    if (location?.method === 'visual' || (location && visualLocation(location)?.method === 'visual')) return '模型解读';
    if (location?.method === 'ocr' || (location && visualLocation(location)?.method === 'ocr')) return '识别文字';
  } catch { /* 普通文字定位仍可用于原文摘录。 */ }
  return '原文摘录';
}

/** 图像解读使用读取时的帧，而非页面编号。实线和参照框必须一起通过核对。 */
function attachmentRegions(location: LocationObject, verifiedDigest?: string): {
  imageBounds?: ImageBounds; referenceBounds?: ImageBounds;
} {
  const box = bounds(location.bbox);
  if (!box || location.page !== 1 || 'part' in location || 'image_part' in location || 'sheet' in location
    || 'node_path' in location) return {};
  if (location.method !== 'visual') {
    return (location.method === 'ocr' || location.method === undefined) && !('image' in location)
      && !('frame_digest' in location) && !('visual_kind' in location) && !('position' in location)
      ? { imageBounds: box } : {};
  }
  if (location.image !== 1 || !verifiedDigest || !/^sha256:[a-f0-9]{64}$/.test(verifiedDigest)
    || location.frame_digest !== verifiedDigest) return {};
  const isPosition = location.visual_kind === 'position';
  if (isPosition ? 'attribute' in location : location.visual_kind !== 'attribute' || 'position' in location) return {};
  const item = object(location[isPosition ? 'position' : 'attribute']);
  const target = bounds(item?.bbox);
  if (!item || !target || !target.every((v, i) => v === box[i]) || typeof item.subject !== 'string'
    || !item.subject.trim()) return {};
  if (!isPosition) return { imageBounds: box };
  if (item.axis !== 'horizontal' && item.axis !== 'vertical') return {};
  if (item.reference === null && item.reference_bbox === null) return { imageBounds: box };
  const other = bounds(item.reference_bbox), i = item.axis === 'horizontal' ? 0 : 1;
  if (!other || typeof item.reference !== 'string' || !item.reference.trim()
    || item.subject.trim().toLowerCase() === item.reference.trim().toLowerCase()
    || !(box[i + 2] < other[i] || other[i + 2] < box[i])) return {};
  return { imageBounds: box, referenceBounds: other };
}

/** 只有整幅原图的坐标可覆盖到图片；PDF 裁图和 Office 嵌图不借用整件文件的坐标。 */
export function citationImageBounds(locator: string): ImageBounds | undefined {
  try {
    const location = object(JSON.parse(locator));
    if (!location) return;
    if (location.locator_kind === 'attachment') return attachmentRegions(location).imageBounds;
    const visual = visualLocation(location);
    if (visual?.path.length === 3 && visual.path[0] === 'document' && visual.path[1] === 'image' && visual.path[2] === '1')
      return visual.bounds;
  } catch { /* 未保留可核对的图像位置时显示整图。 */ }
}

/** 嵌图身份保留原包部件，查看器还须在该版本原件的关系表中确认对应关系。 */
export function citationDocumentImage(locator: string): DocumentImagePosition | undefined {
  try {
    const location = object(JSON.parse(locator));
    if (location?.locator_kind === 'attachment' && typeof location.part === 'string' && location.part
      && typeof location.image_part === 'string' && location.image_part)
      return { part: location.part, imagePart: location.image_part, bounds: bounds(location.bbox) };
    if (!location || location.locator_kind !== 'canonical_node') return;
    const visual = visualLocation(location), raw = location.node_path;
    const path = visual?.path ?? (Array.isArray(raw) && raw.at(-1) === 'author-caption' ? raw.slice(0, -1) : undefined);
    if (!path || !path.every((value: unknown) => typeof value === 'string' && value && !/[\\/]/.test(value)
      && value !== '.' && value !== '..') || path[0] !== 'document' || path[1] !== 'picture'
      || path[2] !== 'part' || !/^[1-9][0-9]*$/.test(path[3]) || !/^anchor-[1-9][0-9]*$/.test(path.at(-1)!)) return;
    const ownerEnd = 4 + Number(path[3]);
    if (!Number.isSafeInteger(ownerEnd) || ownerEnd >= path.length - 2 || path[ownerEnd] !== 'image_part') return;
    return { part: path.slice(4, ownerEnd).join('/'), imagePart: decodeURIComponent(path.slice(ownerEnd + 1, -1).join('')),
      bounds: visual?.bounds };
  } catch { /* 缺少部件身份时保留完整文档，不按图像序号猜测。 */ }
}

export function attachmentPosition(locator: string, quote?: string | null, verifiedImageDigest?: string): { page?: number; sheet?: string; row?: number; column?: number;
  wordNode?: number; wordPart?: string; imageBounds?: ImageBounds; referenceBounds?: ImageBounds; documentImage?: DocumentImagePosition } {
  try {
    const location = object(JSON.parse(locator));
    if (!location || location.locator_kind !== 'attachment') return {};
    const cell = typeof location.cell === 'string' && /^([A-Z]{1,3})([1-9][0-9]{0,6})$/.exec(location.cell);
    const row = cell ? Number(cell[2]) : undefined;
    const column = cell ? [...cell[1]].reduce((value, character) => value * 26 + character.charCodeAt(0) - 64, 0) : undefined;
    const paragraph = Number(ordinal(location.paragraph));
    const wordPart = typeof location.part === 'string' && location.part ? location.part : undefined;
    // 解析器保存完整段落长度；分页摘录只有覆盖完整段落时才参与原文匹配。
    const completeParagraph = location.character === 0 && !location.method && typeof quote === 'string'
      && Number.isSafeInteger(location.paragraph_characters) && Number(location.paragraph_characters) > 0
      && Array.from(quote).length === location.paragraph_characters
      && wordPart !== undefined && Number.isSafeInteger(paragraph) && paragraph > 0;
    return { page: citationPdfPage(location), sheet: typeof location.sheet === 'string' ? location.sheet : undefined,
      row: row && row <= 1048576 ? row : undefined, column: column && column <= 16384 ? column : undefined,
      wordNode: completeParagraph ? paragraph : undefined, wordPart: completeParagraph ? wordPart : undefined,
      ...attachmentRegions(location, verifiedImageDigest), documentImage: citationDocumentImage(locator) };
  } catch { return {}; }
}

export function sourceLocation(locator: string): string {
  const text = locator.trim();
  if (!text.startsWith('{') && !text.startsWith('[')) return text;
  let location: LocationObject | null;
  try { location = object(JSON.parse(text)); }
  catch { return '原文位置'; }
  if (!location) return '原文位置';
  // EvidenceLocatorV1 的 path 是规范结构路径，不保证是公开章节标题。
  // 只显示已有名称的实际位置，不把 byte_range 伪装为字符位置。
  switch (location.locator_kind) {
    case 'attachment': {
      const page = ordinal(location.page), image = ordinal(location.image), paragraph = ordinal(location.paragraph);
      const series = ordinal(location.series), block = ordinal(location.block);
      const sheet = typeof location.sheet === 'string' && location.sheet;
      const cell = typeof location.cell === 'string' && /^[A-Z]{1,3}[1-9][0-9]{0,6}$/.test(location.cell) && location.cell;
      return [sheet && `工作表 ${sheet}`, cell, page && `第 ${page} 页`, paragraph && `第 ${paragraph} 段`,
        series && `图表系列 ${series}`, image && `第 ${image} 幅图`, block && `识别结果 ${block}`,
        location.formula_cache === true && '公式保存值',
        location.method === 'ocr' && '文字识别', location.method === 'visual' && '模型解读',
        location.method === 'author_caption' && '作者说明'].filter(Boolean).join(' · ') || '会话附件';
    }
    case 'plugin_result': {
      if (location.plugin_id === 'lyra_web') {
        const url = resultSourceUrl(locator);
        return (location.content_kind === 'original' ? '网页正文快照' : '网页摘要（非正文）')
          + (url ? ' · ' + new URL(url).hostname : '') + (location.truncated === true ? ' · 截取部分正文' : '');
      }
      const kind = location.content_kind === 'summary' ? '供应商摘要（非原文）'
        : location.content_kind === 'table' ? '查询表格' : '供应商原文切片';
      return `${kind} · 结果快照`;
    }
    case 'canonical_node': {
      const embedded = embeddedLocation(location.embedded_workbook);
      if (embedded) return embedded;
      const worksheet = citationWorksheet(location);
      if (worksheet !== undefined) return `工作表 ${worksheet}`;
      const page = citationPdfPage(location);
      if (page) return `第 ${page} 页`;
      const node = ordinal(location.node_ordinal);
      return node && BigInt(node) > 0n ? `第 ${node} 个内容片段` : '原文片段';
    }
    default: return '原文位置';
  }
}
