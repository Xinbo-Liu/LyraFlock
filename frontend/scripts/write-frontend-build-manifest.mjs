/** 在 Vite 构建前后核对源码身份，再为静态文件闭包生成清单。 */

import { execFileSync } from 'node:child_process';
import {
  closeSync,
  existsSync,
  fstatSync,
  fsyncSync,
  lstatSync,
  mkdtempSync,
  openSync,
  readdirSync,
  readFileSync,
  realpathSync,
  rmSync,
  writeSync
} from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, isAbsolute, relative, resolve, sep } from 'node:path';
import { fileURLToPath } from 'node:url';
import { createHash } from 'node:crypto';

import { resolveFrontendValidationPaths } from '../../scripts/common/frontend-validation-paths.mjs';

const scriptDirectory = dirname(fileURLToPath(import.meta.url));
const webRoot = resolve(scriptDirectory, '..');
const repositoryRoot = resolve(webRoot, '..');
const validation = resolveFrontendValidationPaths('business-workbench', 'build');
const outputRoot = resolve(validation?.distRoot ?? resolve(webRoot, 'dist'));
const manifestPath = resolve(outputRoot, 'frontend-build-manifest.json');
const viteCliPath = resolve(webRoot, 'node_modules/vite/bin/vite.js');

function fail(reason) {
  throw new Error(reason);
}

function canonical(value) {
  if (Array.isArray(value)) return `[${value.map(canonical).join(',')}]`;
  if (value !== null && typeof value === 'object') {
    const members = Object.keys(value).sort().map((key) => `${JSON.stringify(key)}:${canonical(value[key])}`);
    return `{${members.join(',')}}`;
  }
  return JSON.stringify(value);
}

function sha256(bytes) {
  return `sha256:${createHash('sha256').update(bytes).digest('hex')}`;
}

function compareCodePoints(left, right) {
  const leftPoints = Array.from(left, (character) => character.codePointAt(0));
  const rightPoints = Array.from(right, (character) => character.codePointAt(0));
  const sharedLength = Math.min(leftPoints.length, rightPoints.length);
  for (let index = 0; index < sharedLength; index += 1) {
    if (leftPoints[index] !== rightPoints[index]) return leftPoints[index] - rightPoints[index];
  }
  return leftPoints.length - rightPoints.length;
}

function inventory(root) {
  const rootInfo = lstatSync(root);
  if (!rootInfo.isDirectory() || rootInfo.isSymbolicLink()) fail('前端构建输出根不是实际目录');
  const files = [];
  const pending = [root];
  while (pending.length > 0) {
    const directory = pending.pop();
    for (const name of readdirSync(directory).sort()) {
      const path = resolve(directory, name);
      const info = lstatSync(path);
      if (info.isSymbolicLink() || info.dev !== rootInfo.dev) fail('前端构建成员包含链接或跨文件系统目录');
      if (info.isDirectory()) {
        const relativePath = relative(root, path).split(sep).join('/');
        if (!(relativePath === 'assets' || relativePath.startsWith('assets/'))) fail('前端构建含未登记目录');
        pending.push(path);
        continue;
      }
      if (!info.isFile() || info.nlink !== 1 || info.size > 16 * 1024 * 1024) {
        fail('前端构建成员不是有界单链接普通文件');
      }
      const relativePath = relative(root, path).split(sep).join('/');
      if (!(relativePath === 'index.html' || relativePath.startsWith('assets/'))) {
        fail('前端构建含未登记文件');
      }
      const bytes = readFileSync(path);
      const after = lstatSync(path);
      if (bytes.length !== info.size || after.ino !== info.ino || after.size !== info.size
        || after.mtimeMs !== info.mtimeMs) fail('前端构建文件在摘要期间发生变化');
      files.push({ path: relativePath, size: bytes.length, sha256: sha256(bytes) });
    }
  }
  files.sort((left, right) => compareCodePoints(left.path, right.path));
  if (!files.some((file) => file.path === 'index.html') || !files.some((file) => file.path.startsWith('assets/'))) {
    fail('前端构建缺少 HTML 或 assets 文件');
  }
  if (files.reduce((total, file) => total + file.size, 0) > 64 * 1024 * 1024) {
    fail('前端构建总大小超过安装上限');
  }
  return files;
}

const gitEnvironment = {
  ...Object.fromEntries(Object.entries(process.env).filter(([name]) => !name.toUpperCase().startsWith('GIT_'))),
  GIT_DIR: resolve(repositoryRoot, '.git'),
  GIT_WORK_TREE: repositoryRoot,
  GIT_CONFIG_NOSYSTEM: '1',
  GIT_CONFIG_GLOBAL: '/dev/null',
  GIT_NO_REPLACE_OBJECTS: '1',
  GIT_OPTIONAL_LOCKS: '0',
  GIT_TERMINAL_PROMPT: '0'
};
const git = (args, environment = gitEnvironment) => execFileSync(
  'git', ['-c', 'core.fsmonitor=false', '-C', repositoryRoot, ...args],
  { encoding: 'utf8', env: environment, stdio: ['ignore', 'pipe', 'pipe'] }
);

function sourceIdentity() {
  if (!existsSync(gitEnvironment.GIT_DIR) && existsSync(resolve(repositoryRoot, 'release/source-manifest.json'))) {
    const result = execFileSync('uv', [
      'run', '--offline', '--no-python-downloads', '--no-sync', '--project', '.',
      'python', '-B', '-m', 'scripts.common.source_archive'
    ], { cwd: repositoryRoot, encoding: 'utf8', stdio: ['ignore', 'pipe', 'inherit'] });
    const checked = JSON.parse(result);
    if (!/^[a-f0-9]{40}$/.test(checked.sourceCommit) || !/^[a-f0-9]{64}$/.test(checked.sourceStatus)
        || checked.sourceDirty !== false) fail('源码包身份无效');
    return checked;
  }
  const sourceCommit = git(['rev-parse', 'HEAD']).trim();
  let sourceStatus = git(['status', '--porcelain=v1', '--untracked-files=all', '--', '.']);
  if (!/^(?:[0-9a-f]{40}|[0-9a-f]{64})$/.test(sourceCommit)) fail('前端提交身份无效');
  if (sourceStatus.length === 0 && git(['ls-files', '-v', '-z', '--', '.']).split('\0').some(
    (entry) => entry.startsWith('S ') || /^[a-z] /.test(entry)
  )) {
    // 用原始提交的私有索引复核工作树，不修改用户索引或其标志。
    const indexRoot = mkdtempSync(resolve(tmpdir(), 'lyraflock-frontend-git-'));
    try {
      const environment = { ...gitEnvironment, GIT_INDEX_FILE: resolve(indexRoot, 'index') };
      git(['read-tree', sourceCommit], environment);
      const statusPaths = ['.'];
      const relativeIndexRoot = relative(realpathSync(repositoryRoot), realpathSync(indexRoot));
      if (relativeIndexRoot !== '..' && !relativeIndexRoot.startsWith(`..${sep}`) && !isAbsolute(relativeIndexRoot)) {
        statusPaths.push(`:(top,literal,exclude)${relativeIndexRoot.split(sep).join('/')}`);
      }
      sourceStatus = git(['status', '--porcelain=v1', '--untracked-files=all', '--', ...statusPaths], environment);
    } finally {
      rmSync(indexRoot, { recursive: true, force: true });
    }
  }
  return { sourceCommit, sourceStatus, sourceDirty: sourceStatus.length > 0 };
}

// 在本地 npm 依赖上直接启动 Vite，避免 npx/npm exec 在构建期间下载或更换工具。
if (!existsSync(viteCliPath) || !lstatSync(viteCliPath).isFile()) fail('锁定 Vite 构建工具不可用');
const beforeBuild = sourceIdentity();
execFileSync(process.execPath, [viteCliPath, 'build'], { cwd: webRoot, stdio: 'inherit' });
const afterBuild = sourceIdentity();
if (beforeBuild.sourceCommit !== afterBuild.sourceCommit || beforeBuild.sourceStatus !== afterBuild.sourceStatus) {
  fail('前端源码在 Vite 构建期间发生变化，请重新构建');
}
// 构建入口只接受未占用的输出叶；生成完成后才按消费合同核验真实目录。
resolveFrontendValidationPaths('business-workbench', 'serve');
if (existsSync(manifestPath)) fail('前端构建清单已存在，请先重新构建输出目录');

const body = {
  schema_version: 1,
  project: 'business-workbench',
  source_commit: beforeBuild.sourceCommit,
  source_dirty: beforeBuild.sourceDirty,
  files: inventory(outputRoot)
};
const afterInventory = sourceIdentity();
if (beforeBuild.sourceCommit !== afterInventory.sourceCommit || beforeBuild.sourceStatus !== afterInventory.sourceStatus) {
  fail('前端源码在构建清单生成期间发生变化，请重新构建');
}
const record = { ...body, artifact_digest: sha256(Buffer.from(canonical(body), 'utf8')) };
const bytes = Buffer.from(canonical(record), 'utf8');
const descriptor = openSync(manifestPath, 'wx', 0o644);
try {
  const info = fstatSync(descriptor);
  if (!info.isFile() || info.nlink !== 1) fail('前端构建清单文件身份无效');
  writeSync(descriptor, bytes);
  fsyncSync(descriptor);
} finally {
  closeSync(descriptor);
}
