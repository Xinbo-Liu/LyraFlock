/** 验证检索与分页读取的原定位只展示位置，不把摘要、内部路径或字节区间当作用户标签。 */
import { expect, it } from 'vitest';
import { attachmentPosition, citationDocumentImage, citationEvidenceLabel, citationImageBounds, isResultSource,
  resultCitationCoversPage, resultCitationTarget, resultSourceUrl, sourceLocation, type Citation } from './sourceLocation';
import type { ToolResultPage } from '../api/client';
import { citationTarget, materialTarget, materialViewerHref } from '../materials/viewerRoute';

const bytes = { start_byte: '0', end_byte_exclusive: '18' };

it.each([
  [{ locator_kind: 'attachment', page: 2, block: 3, method: 'visual' }, '第 2 页 · 识别结果 3 · 模型解读'],
  [{ locator_kind: 'attachment', sheet: '季度', cell: 'C4', formula_cache: true }, '工作表 季度 · C4 · 公式保存值'],
  [{ locator_kind: 'canonical_node', node_ordinal: 7, node_path: ['document', 'internal_node_ref'],
    byte_range: bytes }, '第 7 个内容片段'],
  [{ locator_kind: 'canonical_node', node_ordinal: 8, node_path: ['document', 'embedded-1', 'table-1'],
    byte_range: bytes, embedded_workbook: {
      source_part: 'word/document.xml', part: 'attachments/budget.xlsx', reference_ordinal: 24,
      sheet: '预算', row_start: 2, row_end: 5, column_start: 1, column_end: 27,
    } }, '嵌入工作簿 attachments/budget.xlsx · 预算 · A2:AA5（Word word/document.xml，引用位置 24）'],
])('检索与分页读取共用的原定位 %j 保持实际序号', (locator, expected) => {
  expect(sourceLocation(JSON.stringify(locator))).toBe(expected);
});

it('普通文字位置不改变', () => {
  expect(sourceLocation('第1段')).toBe('第1段');
});

it('点击规范节点引用时保留版本与片段，只打开有依据的 PDF 页', () => {
  const locate = (path: string[]) => JSON.stringify({
    locator_kind: 'canonical_node', node_ordinal: 15, node_path: path, byte_range: bytes,
  });
  const withPage = locate(['document', 'pdf-page', '3', 'text-000015']);
  expect(sourceLocation(withPage)).toBe('第 3 页');
  expect(citationTarget('space', 'version', withPage, { knowledge_version_ref: 'published' })).toMatchObject({
    spaceRef: 'space', versionRef: 'version', knowledgeVersionRef: 'published', node: 15, page: 3,
  });
  expect(citationTarget('space', 'version', locate(['document', 'table-000015']),
    { knowledge_version_ref: 'published' }, { quote: '季度，第 11—11 行\nA11 · 原文', sheet: '季度', row: 11 }))
    .toMatchObject({ node: 15, knowledgeVersionRef: 'published', sheet: '季度', row: 11 });
  for (const path of [['document', 'text-000015'], ['document', 'pdf-page', '0', 'text-000015']]) {
    const locator = locate(path);
    expect(sourceLocation(locator)).toBe('第 15 个内容片段');
    expect(citationTarget('space', 'version', locator).page).toBeUndefined();
  }
});

it('Word 链接只记录完整规范节点的摘要，截断引文仍按原节点查找', () => {
  const quote = '\n来源依据。', digest = 'sha256:' + 'a'.repeat(64);
  const locator = JSON.stringify({ locator_kind: 'canonical_node', node_ordinal: 2, node_path: ['document', 'text-000002'],
    byte_range: { start_byte: '75', end_byte_exclusive: String(75 + new TextEncoder().encode(quote).length) } });
  expect(citationTarget('space', 'version', locator, undefined, { quote, content_digest: digest }).wordDigest).toBe(digest);
  expect(citationTarget('space', 'version', locator, undefined, { quote: '依据', content_digest: digest }).wordDigest).toBeUndefined();
  const textTarget = citationTarget('space', 'version', locator);
  const query = new URLSearchParams(materialViewerHref({ ...textTarget, returnTo: '#/materials' }).split('?')[1]);
  expect(materialTarget(query)).toMatchObject({ node: 2, wordText: true });
  query.delete('word_text');
  expect(materialTarget(query)).toMatchObject({ node: 2, wordText: false });
  const picture = JSON.stringify({ ...JSON.parse(locator), node_path: ['document', 'picture', 'word', 'document.xml', 'anchor-1',
    'visual-unit', '1', 'ocr', 'ocr-model', '1', 'deployment', '1', 'page', '1'] });
  expect(citationTarget('space', 'version', picture, undefined, { quote, content_digest: digest }))
    .toMatchObject({ node: 2, wordText: false });
});

it('插件快照明确区分供应商摘要，只有无凭据的公开地址可以打开', () => {
  const locator = { locator_kind: 'plugin_result', byte_start: 0, byte_end: 18, content_kind: 'summary',
    source_url: 'https://example.org/report' };
  expect(isResultSource(JSON.stringify(locator))).toBe(true);
  expect(sourceLocation(JSON.stringify(locator))).toBe('供应商摘要（非原文） · 结果快照');
  expect(resultSourceUrl(JSON.stringify(locator))).toBe('https://example.org/report');
  for (const source_url of ['https://user:secret@example.org/report', 'https://example.org/report?token=secret', 'javascript:alert(1)']) {
    expect(resultSourceUrl(JSON.stringify({ ...locator, source_url }))).toBe(null);
  }
  expect(isResultSource('result_123')).toBe(false);
});

it('快照引用按版本、路径和原始字节定位；同名、局部及摘要只保留原摘录', () => {
  const text = '|设备|时长|\n|---|---:|\n|设备甲😀|7.5|';
  const locator = { locator_kind: 'plugin_result', result_ref: 'query_one', data_path: ['sources', 0, 'text'],
    byte_start: 18, byte_end: 18 + new TextEncoder().encode(text).length, content_kind: 'table',
    queried_at: '2026-11-20T01:40:00Z' };
  const citation: Citation = { citation_id: 'part', source_ref: 'query_one', source_version_ref: 'snapshot_first',
    source_label: '同名查询', locator: JSON.stringify(locator), quote: text };
  const page: ToolResultPage = { result_ref: 'query_one', contract_ref: 'plugin.source_result.v1', tool_ref: 'query',
    data_path: locator.data_path, start: 6, end_exclusive: 6 + Array.from(text).length,
    total: 6 + Array.from(text).length, has_more: false, value_json: JSON.stringify(text), citations: [citation] };
  expect(resultCitationTarget(citation)).toMatchObject({ resultRef: 'query_one', sourceVersionRef: 'snapshot_first',
    dataPath: locator.data_path, byteStart: 18, byteEnd: locator.byte_end });
  expect(resultCitationCoversPage(citation, page)).toBe(true);
  for (const changed of [
    { ...citation, source_ref: 'query_other' },
    { ...citation, source_version_ref: 'snapshot_other' },
    { ...citation, locator: JSON.stringify({ ...locator, data_path: ['sources', 1, 'text'] }) },
    { ...citation, locator: JSON.stringify({ ...locator, content_kind: 'summary' }) },
    { ...citation, locator: JSON.stringify({ ...locator, byte_start: 19 }) },
    { ...citation, quote: '设备甲😀' },
  ]) expect(resultCitationCoversPage(changed, page)).toBe(false);
  expect(resultCitationCoversPage(citation, { ...page, citations: [] })).toBe(false);
  expect(resultCitationCoversPage(citation, { ...page, value_json: JSON.stringify(text + '\n') })).toBe(false);
  expect(resultCitationTarget({ ...citation, source_ref: 'other' })).toBeNull();
  expect(resultCitationTarget({ ...citation, locator: JSON.stringify({ ...locator, data_path: [true] }) })).toBeNull();
});

it('未知或损坏结构不回显机器对象，也不捏造位置', () => {
  expect(sourceLocation('{"internal_ref":"private_node"}')).toBe('原文位置');
  expect(sourceLocation('{"locator_kind":')).toBe('原文位置');
  expect(sourceLocation(JSON.stringify({ locator_kind: 'canonical_node', node_ordinal: -1 }))).toBe('原文片段');
});

it('区域坐标只映射已绑定的整张图片，扫描页保留页码，嵌图不借用整页坐标', () => {
  const box = [100, 200, 500, 800];
  const attachment = { locator_kind: 'attachment', page: 1, bbox: box };
  expect(citationImageBounds(JSON.stringify(attachment))).toEqual(box);
  for (const changed of [{ page: 2 }, { image: 1 }, { image_part: 'word/media/image1.png' }, { bbox: [10, 20, 1001, 30] }])
    expect(citationImageBounds(JSON.stringify({ ...attachment, ...changed }))).toBeUndefined();
  const tail = ['visual-unit', '1', 'visual', 'vision', '2', 'deployment', '3', '100,200,500,800', '1'];
  const image = JSON.stringify({ locator_kind: 'canonical_node', node_path: ['document', 'image', '1', ...tail] });
  expect(citationImageBounds(image)).toEqual(box);
  expect(citationEvidenceLabel(image)).toBe('模型解读');
  const page = JSON.stringify({ locator_kind: 'canonical_node', node_ordinal: 4,
    node_path: ['document', 'pdf-page', '2', 'image', '1', ...tail] });
  expect(citationImageBounds(page)).toBeUndefined();
  expect(citationTarget('space', 'version', page).page).toBe(2);
  expect(attachmentPosition(JSON.stringify({ locator_kind: 'attachment', sheet: '预算', cell: 'AA32' })))
    .toMatchObject({ sheet: '预算', row: 32, column: 27 });
});

it('嵌图保留实际部件身份，旧序号和有歧义的规范路径不猜测图片', () => {
  const box = [10, 20, 200, 300], part = 'word/header1.xml', imagePart = 'word/media/image_part/figure.png';
  const attachment = JSON.stringify({ locator_kind: 'attachment', part, image_part: imagePart, image: 3, bbox: box });
  expect(attachmentPosition(attachment).documentImage).toEqual({ part, imagePart, bounds: box });
  const encodedTarget = encodeURIComponent(imagePart);
  const prefix = ['document', 'picture', 'part', '2', 'word', 'header1.xml', 'image_part',
    encodedTarget.slice(0, 6), encodedTarget.slice(6), 'anchor-3'];
  const tail = ['visual-unit', '1', 'visual', 'vision', '2', 'deployment', '3', box.join(','), '1'];
  const canonical = (node_path: string[]) => JSON.stringify({ locator_kind: 'canonical_node', node_path });
  expect(citationDocumentImage(canonical([...prefix, ...tail]))).toEqual({ part, imagePart, bounds: box });
  expect(citationDocumentImage(canonical([...prefix, 'author-caption']))).toEqual({ part, imagePart });
  expect(citationEvidenceLabel(canonical([...prefix, 'author-caption']))).toBe('作者说明');
  expect(citationEvidenceLabel(canonical(['document', 'image', '1', 'author-caption', '2', '1']))).toBe('作者说明');
  for (const [method, label] of [['ocr', '识别文字'], ['visual', '模型解读']]) {
    const namedOwner = [...prefix.slice(0, 4), 'author-caption', ...prefix.slice(5)];
    expect(citationEvidenceLabel(canonical([...namedOwner, ...tail.slice(0, 2), method,
      'author-caption', ...tail.slice(4)]))).toBe(label);
  }
  expect(citationDocumentImage(canonical(['document', 'picture', 'word', 'header1.xml', 'anchor-3', ...tail]))).toBeUndefined();
  expect(citationDocumentImage(canonical([...prefix.slice(0, 3), '3', ...prefix.slice(4), ...tail]))).toBeUndefined();
  expect(citationDocumentImage(JSON.stringify({ locator_kind: 'attachment', part, image: 3, bbox: box }))).toBeUndefined();
});

it('图片、作者说明和图表使用原包保存的宿主工作表，旧路径不推断首表', () => {
  const sheet = ' 经营 表 ', position = ['worksheet', Buffer.from(sheet).toString('base64url')];
  const picture = ['document', 'picture', 'part', '3', 'xl', 'drawings', 'report.xml', 'image_part',
    encodeURIComponent('xl/media/report.png'), 'anchor-1'];
  const chart = ['document', 'chart', 'xl', 'charts', 'revenue.xml', 'series-1', 'point-1'];
  const tail = ['visual-unit', '1', 'visual', 'vision', '2', 'deployment', '1', 'page', '1'];
  const locator = (node_path: string[]) => JSON.stringify({ locator_kind: 'canonical_node', node_ordinal: 7, node_path });
  for (const path of [[...picture, ...position, ...tail], [...picture, ...position, 'author-caption'], [...chart, ...position]]) {
    expect(sourceLocation(locator(path))).toBe(`工作表 ${sheet}`);
    expect(citationTarget('space', 'version', locator(path))).toMatchObject({ node: 7, sheet });
    expect(citationTarget('space', 'version', locator(path)).row).toBeUndefined();
  }
  for (const path of [[...picture, ...tail], chart, [...chart, 'worksheet', '%%%'], [...chart, 'worksheet', '_w']]) {
    expect(citationTarget('space', 'version', locator(path)).sheet).toBeUndefined();
    expect(sourceLocation(locator(path))).toBe('第 7 个内容片段');
  }
});

it('会话 Word 只用已核完整的段落匹配原文，长段切片和分页摘录不误指同文段落', () => {
  const position = { locator_kind: 'attachment', part: 'word/document.xml', paragraph: 2, character: 0 };
  for (const part of ['word/document.xml', 'documents/body.xml']) for (const quote of ['完整段落', '甲'.repeat(4000), '𠮷'.repeat(4000)]) {
    const locator = JSON.stringify({ ...position, part, paragraph_characters: Array.from(quote).length });
    expect(attachmentPosition(locator, quote).wordNode).toBe(2);
    expect(attachmentPosition(locator, quote).wordPart).toBe(part);
    expect(attachmentPosition(locator, Array.from(quote).slice(1).join('')).wordNode).toBeUndefined();
    expect(attachmentPosition(locator).wordNode).toBeUndefined();
  }
  const long = { ...position, paragraph_characters: 4002 };
  expect(attachmentPosition(JSON.stringify(long), '甲'.repeat(4000)).wordNode).toBeUndefined();
  expect(attachmentPosition(JSON.stringify({ ...long, character: 4000 }), '尾句').wordNode).toBeUndefined();
  expect(attachmentPosition(JSON.stringify(position), '尾句').wordNode).toBeUndefined();
  for (const changed of [{ method: 'visual' }, { method: 'ocr' }, { part: '' }, { part: null }, { character: 1 }]) {
    expect(attachmentPosition(JSON.stringify({ ...position, paragraph_characters: 2, ...changed }), '尾句').wordNode).toBeUndefined();
  }
  expect(attachmentPosition(JSON.stringify({ ...position, part: 'word/header1.xml', paragraph_characters: 2 }), '尾句'))
    .toMatchObject({ wordNode: 2, wordPart: 'word/header1.xml' });
});

it('独立原图按已验原件匹配图帧，双框须在声明轴上严格分离', () => {
  const digest = 'sha256:' + 'e'.repeat(64), box = [10, 20, 250, 190], other = [15, 200, 910, 310];
  const position = { bbox: box, axis: 'vertical', subject: '[2]', reference: '标注', reference_bbox: other };
  const image = { locator_kind: 'attachment', page: 1, image: 1, bbox: box, frame_digest: digest,
    method: 'visual', visual_kind: 'position', position };
  const locate = (change: object) => attachmentPosition(JSON.stringify({ ...image, ...change }), null, digest);
  expect(attachmentPosition(JSON.stringify(image)).imageBounds).toBeUndefined();
  expect(locate({})).toMatchObject({ imageBounds: box, referenceBounds: other });
  const single = locate({ position: { ...position, reference: null, reference_bbox: null } });
  expect(single.imageBounds).toEqual(box);
  expect(single.referenceBounds).toBeUndefined();
  for (const change of [{ frame_digest: 'sha256:' + 'b'.repeat(64) }, { image: 2 }, { image: undefined }, { page: 2 },
    { part: 'word/document.xml' }, { image_part: 'media/x.png' }, { sheet: 'Sheet1' }, { attribute: { bbox: box } },
    { bbox: [10, 15, 250, 190] }, ...[{ reference_bbox: null }, { reference_bbox: [15, 190, 910, 310] },
      { reference_bbox: [15, 200, 910, 1001] }, { axis: 'horizontal' }, { reference: '[2]' }]
      .map(values => ({ position: { ...position, ...values } }))]) {
    expect(locate(change).imageBounds).toBeUndefined();
    expect(locate(change).referenceBounds).toBeUndefined();
  }
});
