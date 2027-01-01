// 配置工作台的单页 React 构建；业务 API 使用当前 Origin，不由构建工具转发。
import react from '@vitejs/plugin-react';
import { defineConfig } from 'vitest/config';
import { build, type Plugin } from 'vite';
import { appendFileSync, cpSync, mkdirSync, readFileSync } from 'node:fs';
import { createHash } from 'node:crypto';
import { resolve } from 'node:path';

import { resolveFrontendValidationPaths } from '../scripts/common/frontend-validation-paths.mjs';

// Vite 的主包和预览页清单都不包含表格 Worker 及 JSZip 浏览器包内嵌的依赖。
function previewNotices(): string {
  const read = (file: string) => readFileSync(resolve(import.meta.dirname, 'node_modules', file), 'utf8');
  const sheetHeader = read('xlsx/xlsx.mjs').split('\n', 1)[0];
  // 同版 pako 的 lib/zlib 源文件共用这份声明，根目录的 MIT 许可不含它。
  const zlib = read('pako/lib/zlib/deflate.js').match(/^\/\/ \(C\)[^\n]*(?:\n\/\/[^\n]*)*/m)?.[0];
  if (!sheetHeader.includes('SheetJS') || !zlib?.includes('This notice may not be removed'))
    throw new Error('请复核 SheetJS 和 pako 原包的版权与许可声明');
  return [
    '## SheetJS (xlsx)', sheetHeader, read('xlsx/LICENSE'),
    '## JSZip embedded dependencies',
    '### pako', read('pako/LICENSE'), zlib,
    '### lie', read('lie/license.md'),
    '### immediate', read('immediate/LICENSE.txt'),
    '### setimmediate', read('setimmediate/LICENSE.txt'),
  ].join('\n\n');
}

// 不透明源的预览页不能请求同源 ES 模块。独立构建普通脚本，保留现有 CSP 和依赖许可。
function previewAssets(outDir: string): Plugin {
  const htmlPath = 'assets/document-frame.html';
  async function render() {
    const output = await build({
      configFile: false, publicDir: false, logLevel: 'warn',
      build: {
        target: 'es2022', write: false, license: { fileName: 'word-licenses.txt' },
        lib: { entry: resolve(import.meta.dirname, 'src/materials/documentFrame.ts'), formats: ['iife'], name: 'WordFrame' },
      },
    });
    const bundle = Array.isArray(output) ? output[0] : output;
    if (!('output' in bundle)) throw new Error('Word 预览脚本构建未完成');
    const script = bundle.output.find(item => item.type === 'chunk');
    const license = bundle.output.find(item => item.fileName === 'word-licenses.txt');
    if (!script || script.imports.length || script.dynamicImports.length || license?.type !== 'asset')
      throw new Error('Word 预览脚本或依赖许可不完整');
    const hash = createHash('sha256').update(script.code).digest('hex').slice(0, 16);
    const file = `assets/document-${hash}.js`;
    const html = readFileSync(resolve(import.meta.dirname, htmlPath), 'utf8')
      .replace('<!-- word-renderer -->', `<script src="/${file}"></script>`);
    return { file, html, code: script.code, license: license.source };
  }
  let licenses: string | Uint8Array | undefined;
  return {
    name: 'preview-assets',
    async generateBundle() {
      const frame = await render();
      this.emitFile({ type: 'asset', fileName: frame.file, source: frame.code });
      this.emitFile({ type: 'asset', fileName: htmlPath, source: frame.html });
      licenses = frame.license;
    },
    closeBundle() {
      if (licenses) {
        const path = resolve(outDir, 'assets/dependency-licenses.txt');
        appendFileSync(path, '\n\n');
        appendFileSync(path, licenses);
        appendFileSync(path, '\n\n' + previewNotices());
      }
    },
    async configureServer(server) {
      const frame = await render();
      server.middlewares.use((request, response, next) => {
        const path = request.url?.split('?')[0];
        if (path !== '/' + htmlPath && path !== '/' + frame.file) return next();
        const html = path === '/' + htmlPath;
        response.setHeader('Content-Type', html ? 'text/html; charset=utf-8' : 'text/javascript');
        response.end(html ? frame.html : frame.code);
      });
    },
  };
}

export default defineConfig(({ command }) => {
  const validationPaths = resolveFrontendValidationPaths('business-workbench', process.env.VITEST ? 'test' : command);
  const outDir = validationPaths?.distRoot ?? resolve(import.meta.dirname, 'dist');
  return {
    plugins: [react(), ...(process.env.VITEST ? [] : [previewAssets(outDir)]), {
      name: 'pdf-rendering-resources',
      apply: 'build',
      closeBundle() {
        for (const directory of ['cmaps', 'standard_fonts', 'wasm']) {
          const destination = resolve(outDir, 'assets/pdfjs', directory);
          mkdirSync(destination, { recursive: true });
          cpSync(resolve(import.meta.dirname, 'node_modules/pdfjs-dist', directory), destination, { recursive: true });
        }
      }
    }],
    cacheDir: validationPaths?.viteCacheRoot,
    test: {
      maxWorkers: 2,
      ...(validationPaths?.junitPath ? { reporters: ['default', 'junit'],
        outputFile: { junit: validationPaths.junitPath } } : {})
    },
    build: {
      target: 'es2022',
      license: { fileName: 'assets/dependency-licenses.txt' },
      sourcemap: false,
      emptyOutDir: validationPaths === undefined,
      outDir: validationPaths?.distRoot,
      rollupOptions: { input: { main: resolve(import.meta.dirname, 'index.html') } }
    }
  };
});
