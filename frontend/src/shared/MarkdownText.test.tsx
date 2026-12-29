/** Markdown 显示验收：结构和复制原文保真、原生 HTML 字面展示与外部媒体阻断。 */
// @vitest-environment jsdom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import { MarkdownText } from './MarkdownText';

afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); document.body.replaceChildren(); });
it.each([
  { text: '预算为120万元。', whole: true, count: 0 },
  { text: '预算为120万元。', whole: false, count: 1 },
  { text: '预算为120万元。\r\n', whole: true, count: 0 },
  { text: '第一段。\n\n第二段。', whole: true, count: 2 },
  { text: '```python\nprint(120)\n```', whole: true, count: 1 },
])('整答入口 $whole 时仅合并逐字符一致的单区块：「$text」', async ({ text, whole, count }) => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  try {
    await act(async () => root.render(<MarkdownText text={text} wholeTextCopyMatchesSource={whole} />));
    expect(host.querySelectorAll('button')).toHaveLength(count);
    expect(host.querySelectorAll('.markdown-block--copyable')).toHaveLength(count);
    for (const button of host.querySelectorAll('button')) {
      expect(button.getAttribute('aria-label')).toMatch(/^复制/);
      expect(button.textContent).toBe('');
    }
  } finally { await act(async () => root.unmount()); }
});

it('渲染 GFM 结构并保留原生 HTML 字面文字，阻断恶意链接与外部图片', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const rootElement = document.createElement('div'); document.body.append(rootElement);
  const root = createRoot(rootElement);
  const answer = [
    '# 分析结果', '', '- 完成核对', '- 保留来源', '',
    '|项目|金额|', '|---|---:|', '|A|120|', '',
    '`code`', '', '<script>alert(1)</script>',
    '[危险](javascript:alert(1))', '![外链](https://example.com/tracker.png)',
    '<img src=x onerror=alert(1)>', '',
    'inline <script>sk-<span / >literal</script>', '', '<textarea>sk&#45;literal</textarea>', '', 'sk-\0literal'
  ].join('\n');
  try {
    await act(async () => root.render(<MarkdownText text={answer} />));
    expect(rootElement.querySelector('h1')?.textContent).toBe('分析结果');
    expect(rootElement.querySelectorAll('li')).toHaveLength(2);
    expect([...rootElement.querySelectorAll('thead th')].map(cell => cell.textContent)).toEqual(['项目', '金额']);
    expect([...rootElement.querySelectorAll('tbody td')].map(cell => cell.textContent)).toEqual(['A', '120']);
    expect(rootElement.querySelector('code')?.textContent).toBe('code');
    expect(rootElement.querySelector('script')).toBeNull();
    expect(rootElement.textContent).toContain('<script>alert(1)</script>');
    expect(rootElement.textContent).toContain('inline <script>sk-<span / >literal</script>');
    expect(rootElement.textContent).toContain('<textarea>sk&#45;literal</textarea>');
    expect(rootElement.textContent).toContain('sk-\uFFFDliteral');
    expect(rootElement.querySelector('img')).toBeNull();
    expect(rootElement.querySelector('a[href^="javascript:"]')).toBeNull();
    expect(rootElement.querySelector('[onerror]')).toBeNull();
  } finally { await act(async () => root.unmount()); }
});

it('区块复制保留原文换行，引用增强遵守标准链接、代码与转义语法', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const writeText = vi.fn().mockResolvedValue(undefined);
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
  const host = document.createElement('div'); document.body.append(host);
  const root = createRoot(host);
  const onCitation = vi.fn();
  const code = '  print("[^2]")\r\n  print(120)\n';
  const table = '|甲|乙|\r|---|---|\r|1|2|\r';
  const list = '- 第一项\r\n  - 子项';
  const text = `结论[^1]，示例 \`[^2]\`。\n\n${list}\n\n\`\`\`python\r\n${code}\`\`\`\n\n${table}`;
  try {
    await act(async () => root.render(<MarkdownText text={text} citationNumbers={[1, 2]} onCitation={onCitation} />));
    expect(host.querySelectorAll('.markdown-block')).toHaveLength(4);
    const body = host.querySelector<HTMLElement>('.markdown-body')!;
    expect(body.tabIndex).toBe(0);
    expect([...body.querySelectorAll('button')].every(button => button.tabIndex === -1)).toBe(true);
    body.focus();
    await act(async () => body.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowDown', bubbles: true })));
    expect(document.activeElement).toBe(body.querySelector('button'));
    await act(async () => document.activeElement!.dispatchEvent(new KeyboardEvent('keydown', { key: 'End', bubbles: true })));
    expect(document.activeElement?.getAttribute('aria-label')).toBe('复制表格');
    await act(async () => document.activeElement!.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true })));
    expect(document.activeElement).toBe(body);
    expect(host.querySelectorAll('a[href^="#citation-"]')).toHaveLength(1);
    await act(async () => host.querySelector<HTMLAnchorElement>('a')!.click());
    expect(onCitation).toHaveBeenCalledWith(1, host.querySelector('a'));
    await act(async () => host.querySelector<HTMLButtonElement>('button[aria-label="复制代码"]')!.click());
    expect(writeText).toHaveBeenLastCalledWith(code);
    await act(async () => host.querySelector<HTMLButtonElement>('button[aria-label="复制表格"]')!.click());
    expect(writeText).toHaveBeenLastCalledWith(table);
    await act(async () => host.querySelectorAll<HTMLButtonElement>('button[aria-label="复制区块"]')[1].click());
    expect(writeText).toHaveBeenLastCalledWith(list);
    const encoded = 'sk&#45;synthetic12345678901234567890';
    const bare = '裸网址 https://example.org/[^1] 与 www.example.org/[^1]，邮箱 user@example.org。';
    const links = [
      '引用[^1]，无效[^2]，转义\\[^1]。',
      `[^1](javascript:${encoded})`, `[^1][location]`,
      `\`[^1](javascript:${encoded})\``,
      `[^1](https://example.org)`, bare,
      '网址转义 https://example.org/\\[^1]，`www.example.org/[^1]`。',
      '<https://example.org/angle>，<user@example.org>', `[location]: javascript:${encoded}`
    ].join('\n\n');
    await act(async () => root.render(<MarkdownText text={links} citationNumbers={[1]} onCitation={onCitation} />));
    expect(host.querySelectorAll('a[href^="#citation-"]')).toHaveLength(3);
    expect(host.querySelectorAll('a:not([href])')).toHaveLength(2);
    expect([...host.querySelectorAll('a[href^="https:"]')].map(link => link.getAttribute('href')))
      .toEqual(['https://example.org', 'https://example.org/angle']);
    expect(host.querySelectorAll('a[href^="mailto:"]')).toHaveLength(1);
    expect(host.querySelector('a[href="https://example.org"]')?.textContent).toBe('^1');
    expect(host.textContent).toContain('无效[^2]，转义[^1]');
    expect(host.querySelector('code')?.textContent).toBe(`[^1](javascript:${encoded})`);
    expect(host.textContent).not.toContain(encoded.replace('&#45;', '-'));
    expect(host.textContent).toContain('网址转义 https://example.org/[^1]');
    const bareBlock = [...host.querySelectorAll('.markdown-block')].find(block => block.textContent?.includes('裸网址'))!;
    await act(async () => bareBlock.querySelector<HTMLButtonElement>('button[aria-label="复制区块"]')!.click());
    expect(writeText.mock.lastCall![0]).toContain(bare);
  } finally { await act(async () => root.unmount()); }
});

it('代码复制只去掉解析区块末尾的围栏，保留内嵌分隔字符和未闭合源码', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const writeText = vi.fn().mockResolvedValue(undefined);
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  const sources = ['前段\u2028```\u2028中段\u2029```\u2029后段\r\n', '源码\r~~~\t\r继续\r', '未闭合源码\n```\t\n'];
  const text = `\`\`\`text\r\n${sources[0]}\`\`\`\r\n\r\n~~~text\r${sources[1]}~~~~ \r\r\`\`\`text\n${sources[2]}`;
  try {
    await act(async () => root.render(<MarkdownText text={text} />));
    const buttons = host.querySelectorAll<HTMLButtonElement>('button[aria-label="复制代码"]');
    expect(buttons).toHaveLength(sources.length);
    for (const [index, button] of [...buttons].entries()) {
      await act(async () => button.click());
      expect(writeText).toHaveBeenLastCalledWith(sources[index]);
    }
  } finally { await act(async () => root.unmount()); }
});

it('父级更新保留复制反馈与当前引用回调，正文及复制范围变化立即生效', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const writeText = vi.fn().mockResolvedValue(undefined);
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  const previousCitation = vi.fn(), currentCitation = vi.fn();
  const text = '结论[^1]';
  try {
    await act(async () => root.render(<MarkdownText text={text} citationNumbers={[1]} onCitation={previousCitation} />));
    await act(async () => host.querySelector('button')!.click());
    await act(async () => root.render(<MarkdownText text={text} citationNumbers={[1]} onCitation={currentCitation} />));
    expect(host.querySelector('[role="status"]')?.textContent).toBe('已复制');
    await act(async () => host.querySelector<HTMLAnchorElement>('a')!.click());
    expect(previousCitation).not.toHaveBeenCalled();
    expect(currentCitation).toHaveBeenCalledExactlyOnceWith(1, host.querySelector('a'));
    await act(async () => root.render(<MarkdownText text={text} citationNumbers={[]} wholeTextCopyMatchesSource />));
    expect(host.querySelector('a')).toBeNull();
    expect(host.querySelector('button')).toBeNull();
    await act(async () => root.render(<MarkdownText text="修订后的正文" />));
    expect(host.textContent).not.toContain('结论');
    await act(async () => host.querySelector('button')!.click());
    expect(writeText).toHaveBeenLastCalledWith('修订后的正文');
  } finally { await act(async () => root.unmount()); }
});

it('草稿引用沿正文语法显示可读标记，不提供编号跳转与原始区块复制', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  const reference = '😀'.repeat(256);
  const text = [
    `结论[^call_alpha][^${reference}]。`,
    '- 复核[^call_alpha]',
    '`[^code_example]`，转义\\[^escaped_example]。',
    '[^link_example](https://example.org)，[^defined_example][location]',
    '[location]: https://example.org/reference'
  ].join('\n\n');
  try {
    await act(async () => root.render(<MarkdownText text={text} draft />));
    expect([...host.querySelectorAll('sup')].map(marker => marker.textContent)).toEqual(['[引用]', '[引用]', '[引用]']);
    expect(host.textContent).not.toContain('call_alpha');
    expect(host.textContent).not.toContain(reference);
    expect(host.querySelector('code')?.textContent).toBe('[^code_example]');
    expect(host.textContent).toContain('转义[^escaped_example]');
    expect([...host.querySelectorAll('a')].map(link => [link.getAttribute('href'), link.textContent]))
      .toEqual([['https://example.org', '^link_example'], ['https://example.org/reference', '^defined_example']]);
    expect(host.querySelector('button')).toBeNull();
    await act(async () => root.render(<MarkdownText text="结论[^1][^2]。" citationNumbers={[1, 2]} />));
    expect([...host.querySelectorAll('sup a')].map(marker => marker.textContent)).toEqual(['[1]', '[2]']);
    expect(host.querySelector('button')).not.toBeNull();
  } finally { await act(async () => root.unmount()); }
});

it('链接定义只提供解析上下文，不产生空区块；分隔线及代码仍可见且保留复制原文', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const writeText = vi.fn().mockResolvedValue(undefined);
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  const paragraph = '[普通链接][reference]，结论[^1]。';
  const definitions = Array.from({ length: 14 }, (_, index) => `[^read:${index + 1}]: /source-${index + 1}`).join('\n');
  const text = `${paragraph}\n\n---\n\n\`\`\`markdown\n[^read:1]: /example\n\`\`\`\n\n[reference]: https://example.org\n${definitions}`;
  const onCitation = vi.fn();
  try {
    await act(async () => root.render(<MarkdownText text={text} citationNumbers={[1]} onCitation={onCitation} wholeTextCopyMatchesSource />));
    expect(host.querySelectorAll('.markdown-block')).toHaveLength(3);
    expect(host.querySelectorAll('button')).toHaveLength(3);
    expect(host.querySelector('a[href="https://example.org"]')?.textContent).toBe('普通链接');
    expect(host.querySelector('hr')).not.toBeNull();
    expect(host.querySelector('code')?.textContent).toBe('[^read:1]: /example\n');
    await act(async () => host.querySelector<HTMLAnchorElement>('a[href="#citation-1"]')!.click());
    expect(onCitation).toHaveBeenCalledExactlyOnceWith(1, host.querySelector('a[href="#citation-1"]'));
    await act(async () => host.querySelector<HTMLButtonElement>('button[aria-label="复制区块"]')!.click());
    expect(writeText).toHaveBeenLastCalledWith(paragraph);
    await act(async () => host.querySelector<HTMLButtonElement>('button[aria-label="复制代码"]')!.click());
    expect(writeText).toHaveBeenLastCalledWith('[^read:1]: /example\n');
    await act(async () => root.render(<MarkdownText text={definitions} />));
    expect(host.querySelector('.markdown-block')).toBeNull();
    expect(host.querySelector('button')).toBeNull();
  } finally { await act(async () => root.unmount()); }
});

it('原件文件脚注显示标签和定位，不借当前轮的来源地址跳转', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  try {
    await act(async () => root.render(<MarkdownText fileFootnotes text={
      '原件结论[^2]。\n\n[^2]: 年报\\_原件 · 第 18 页\n\n## 限制说明\n\n- 限于已披露材料'
    } />));
    expect(host.querySelector('a')).toBeNull();
    expect(host.textContent).toContain('原件结论[2]。');
    expect(host.textContent).toContain('[2] 年报_原件 · 第 18 页');
    expect(host.textContent).toContain('限于已披露材料');
  } finally { await act(async () => root.unmount()); }
});
