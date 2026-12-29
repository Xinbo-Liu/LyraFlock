/** 保留 Markdown 区块复制和引用编号；原生 HTML 显示字面文本，生成的 HTML 经净化且禁止外部图片。 */
import { useMemo } from 'react';
import DOMPurify from 'dompurify';
import { Marked, Tokenizer } from 'marked';
import { CopyTextButton } from './CopyTextButton';

const ALLOWED_TAGS = [
  'p', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'strong', 'em', 'del', 's', 'ul', 'ol', 'li',
  'blockquote', 'pre', 'code', 'a', 'table', 'thead', 'tbody', 'tr', 'th', 'td',
  'hr', 'br', 'sup', 'sub'
];

function originalNewlines(source: string) {
  const endings = source.match(/\r\n?|\n/g) ?? [];
  let index = 0;
  return (value: string) => value.replace(/\n/g, () => endings[index++]);
}

function codeSource(raw: string, fallback: string): string {
  const opening = /^ {0,3}(`{3,}|~{3,})[^\r\n]*(?:\r\n?|\n)/.exec(raw);
  if (!opening) return originalNewlines(raw)(fallback);
  const body = raw.slice(opening[0].length), fence = opening[1];
  // Marked 的闭合围栏位于区块末尾；CR/LF 之外的分隔字符仍属于源码。
  const closing = new RegExp(`(^|\\r\\n?|\\n) {0,3}${fence[0]}{${fence.length},} *(?:\\r\\n?|\\n)?$`).exec(body);
  return closing ? body.slice(0, closing.index + closing[1].length) : body;
}

export function MarkdownText({ text, citationNumbers = [], onCitation, wholeTextCopyMatchesSource = false, draft = false,
  fileFootnotes = false, showBlockCopy = true, inspectSources = false }: {
  text: string; citationNumbers?: readonly number[];
  onCitation?: (number: number, entry: HTMLElement) => void; wholeTextCopyMatchesSource?: boolean;
  draft?: boolean; fileFootnotes?: boolean; showBlockCopy?: boolean; inspectSources?: boolean;
}) {
  const citationKey = citationNumbers.join(',');
  const blocks = useMemo(() => {
    const numbers = new Set(citationKey.split(',').map(Number)), footnotes = new Set<number>();
    const blockCitations = new Set<number>();
    const parser = new Marked({ async: false, gfm: true, breaks: true, renderer: {
      html: token => token.text.replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;')
    }, tokenizer: {
      tag(source) {
        // 字面 HTML 不改变后续 Markdown 的解析状态；保留外层链接的原上下文。
        const { inRawBlock, inLink } = this.lexer.state;
        const token = Tokenizer.prototype.tag.call(this, source);
        Object.assign(this.lexer.state, { inRawBlock, inLink });
        return token;
      },
      // 裸网址和邮箱保留文字；显式链接及尖括号链接仍由原生语法识别。
      url: () => undefined
    } });
    if (fileFootnotes) parser.use({ extensions: [{
      name: 'fileFootnote', level: 'block',
      tokenizer(source) {
        const match = /^ {0,3}\[\^([1-9]\d*)\]:[ \t]*([^\n]*)(?:\n|$)/.exec(source);
        if (!match) return;
        footnotes.add(Number(match[1]));
        return { type: 'fileFootnote', raw: match[0], number: Number(match[1]), tokens: this.lexer.inline(match[2]) };
      },
      renderer(token) {
        return `<p><sup>[${token.number}]</sup> ${this.parser.parseInline(token.tokens!)}</p>`;
      }
    }] });
    // 草稿流只提前发布已核来源标记；正式编号与跳转属于最终结果。行内规则不进入代码 token。
    parser.use({ extensions: [{
      name: 'sourceCitation', level: 'inline', start: source => source.indexOf('[^'),
      tokenizer(source) {
        const match = (draft ? /^\[\^([^\]\r\n]{1,256})\]/u : /^\[\^([1-9]\d*)\]/).exec(source);
        if (match && (draft || numbers.has(Number(match[1])) || footnotes.has(Number(match[1])))) {
          // 标准链接先消费完整语法，引用增强不把链接目标转成可见正文。
          const tokenizer = this.lexer.options.tokenizer;
          const link = tokenizer?.link(source) ?? tokenizer?.reflink(source, this.lexer.tokens.links);
          if (link && link.type !== 'text') return link;
          return { type: 'sourceCitation', raw: match[0], number: Number(match[1]) };
        }
      },
      renderer(token) {
        if (draft) return '<sup>[引用]</sup>';
        if (!numbers.has(token.number)) return `<sup>[${token.number}]</sup>`;
        blockCitations.add(token.number);
        return `<sup><a href="#citation-${token.number}">[${token.number}]</a></sup>`;
      }
    }] });
    const tokens = parser.lexer(text);
    const sourceText = originalNewlines(text);
    // 定义仅提供整篇链接上下文；空白与定义都不创建展示或复制区块。
    return tokens.flatMap(token => {
      // Marked 统一换行用于解析；复制按各区块在原文中的换行顺序还原。
      const raw = sourceText(token.raw);
      if (token.type === 'space' || token.type === 'def') return [];
      blockCitations.clear();
      // 使用同一次 Markdown 渲染识别真正展示的脚注，保留整篇的链接定义。
      const rendered = parser.parser(Object.assign([token], { links: tokens.links }));
      return [{
        html: DOMPurify.sanitize(rendered.replaceAll('\0', '\uFFFD'), {
          ALLOWED_TAGS, ALLOWED_ATTR: ['href', 'title', 'colspan', 'rowspan', 'align'], ALLOW_DATA_ATTR: false
        }),
        citations: [...blockCitations], inspectable: ['paragraph', 'list', 'table', 'blockquote'].includes(token.type),
        text: token.type === 'code' ? codeSource(raw, token.text) : raw,
        label: token.type === 'code' ? '复制代码' : token.type === 'table' ? '复制表格' : '复制区块'
      }];
    });
  }, [text, citationKey, draft, fileFootnotes]);
  const hasBlockCopies = showBlockCopy && !draft && blocks.some(block => block.text)
    && !(wholeTextCopyMatchesSource && blocks.length === 1 && blocks[0].text === text);
  // 正文与复制范围未变时复用区块；复制反馈由按钮自身更新，引用事件使用当前回调。
  const content = useMemo(() => blocks.map((block, index) => {
    // 仅省去与外层整答逐字符相同的入口；代码去围栏和 Markdown 原文复制仍各有其范围。
    const copyable = hasBlockCopies && Boolean(block.text);
    return <div className={`markdown-block${copyable ? ' markdown-block--copyable' : ''}`} key={index}
      tabIndex={copyable ? -1 : undefined}
      data-evidence={inspectSources && block.inspectable ? (block.citations.length ? 'linked' : 'unlinked') : undefined}>
      {copyable && <CopyTextButton text={block.text} label={block.label} appearance="icon" tabIndex={-1} />}
      <div className="markdown-block-content" dangerouslySetInnerHTML={{ __html: block.html }} />
      {inspectSources && block.inspectable && <small className="visually-hidden">{block.citations.length
        ? `本区块行内来源 ${block.citations.map(number => `[${number}]`).join('、')}` : '本区块未附行内来源'}</small>}
    </div>;
  }), [blocks, hasBlockCopies, inspectSources]);
  return <div className="message-text markdown-body" role="group" aria-label="正文" tabIndex={hasBlockCopies ? 0 : undefined}
    aria-description={hasBlockCopies ? '轻点区块或按下方向键进入区块复制，上下方向键切换，Escape 返回正文入口。' : undefined}
    onKeyDown={event => {
      const target = event.target;
      if (!(target instanceof HTMLElement) || (target !== event.currentTarget && !target.matches('button.copy-action'))) return;
      if (event.key === 'Escape' && target !== event.currentTarget) {
        event.preventDefault(); event.currentTarget.focus(); return;
      }
      if (!['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) return;
      const buttons = Array.from(event.currentTarget.querySelectorAll<HTMLButtonElement>(':scope > .markdown-block--copyable > .copy-tools > button.copy-action'))
        .filter(button => !button.disabled);
      if (!buttons.length) return;
      const current = buttons.indexOf(target as HTMLButtonElement);
      const index = event.key === 'Home' ? 0 : event.key === 'End' ? buttons.length - 1
        : event.key === 'ArrowDown' ? (current + 1) % buttons.length
          : current < 0 ? buttons.length - 1 : (current - 1 + buttons.length) % buttons.length;
      event.preventDefault(); buttons[index].focus();
    }} onClick={event => {
    const target = event.target instanceof Element && event.target.closest('a');
    const match = target && /^#citation-(\d+)$/.exec(target.getAttribute('href') ?? '');
    if (match && onCitation && citationNumbers.includes(Number(match[1]))) {
      event.preventDefault(); onCitation(Number(match[1]), target);
    }
  }}>
    {inspectSources && blocks.some(block => block.inspectable) &&
      <p className="source-key">左侧实线表示有行内来源，虚线表示未附行内来源。</p>}
    {content}
  </div>;
}
