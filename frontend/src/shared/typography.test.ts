/** 只检查工作台自有样式，原文预览仍由文档格式和阅读器排版。 */
import { globSync, readFileSync } from 'node:fs';
import { join, resolve } from 'node:path';
import { expect, it } from 'vitest';

const source = resolve(import.meta.dirname, '..');

it('工作台页面只能引用统一字号、行距、字重和字体，不能另建一套排版变量', () => {
  const files = globSync('**/*.css', { cwd: source });
  expect(files).toContain('styles.css');
  const shared = readFileSync(join(source, 'styles.css'), 'utf8');
  const tokens = new Set(Array.from(shared.matchAll(/(--(?:type|weight)-[\w-]+)\s*:/g), match => match[1]));
  const issues: string[] = [];
  for (const file of files) {
    const css = readFileSync(join(source, file), 'utf8').replace(/\/\*[\s\S]*?\*\//g, '');
    if (file !== 'styles.css' && /--(?:type|font|weight)-[\w-]+\s*:/.test(css)) issues.push(file + ' 重定义字体变量');
    for (const [declaration, property, raw] of css.matchAll(/(?<![\w-])(font(?:-size|-family|-weight)?|line-height)\s*:\s*([^;}]+)/gi)) {
      const value = raw.trim();
      if (value === 'inherit') continue;
      if (file === 'styles.css' && property === 'font-family' && value === 'var(--font-ui)') continue;
      const token = value.match(/^var\((--[\w-]+)\)$/)?.[1];
      if (token && tokens.has(token) && (property === 'font' && token.startsWith('--type-')
        || property === 'font-weight' && token.startsWith('--weight-'))) continue;
      issues.push(file + ' ' + declaration);
    }
  }
  expect(issues).toEqual([]);
});

it('组件不通过内联样式绕过统一排版', () => {
  const components = globSync('**/*.tsx', { cwd: source, exclude: ['**/*.test.tsx'] });
  expect(components.length).toBeGreaterThan(0);
  expect(components.filter(file => /\b(?:fontFamily|fontSize|fontWeight|lineHeight|font)\s*[:=]/.test(
    readFileSync(join(source, file), 'utf8'),
  ))).toEqual([]);
});
