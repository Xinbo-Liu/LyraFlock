/** 为前端验证派生仓库外、按项目隔离的构建与 Vite 缓存路径。 */

import { lstatSync, realpathSync } from 'node:fs';
import { dirname, isAbsolute, relative, resolve, sep } from 'node:path';
import { fileURLToPath } from 'node:url';

export const FRONTEND_VALIDATION_EVIDENCE_ENVIRONMENT = 'LYRAFLOCK_AGENT_TEST__EVIDENCE_ROOT';
export const FRONTEND_VALIDATION_JUNIT_ENVIRONMENT = 'LYRAFLOCK_AGENT_TEST__VITEST_JUNIT_OUTPUT';

const repositoryRoot = resolve(dirname(fileURLToPath(import.meta.url)), '../..');
const projectLeaves = Object.freeze({
  'business-workbench': Object.freeze({
    dist: 'business-workbench-dist',
    viteCache: 'business-workbench-vite-cache'
  })
});
const supportedCommands = new Set(['build', 'serve', 'test']);

/**
 * 解析当前验证轮次的固定前端输出叶；未设置验证环境时保持 Vite 原生默认路径。
 *
 * @param {'business-workbench'} project 前端项目身份。
 * @param {'build' | 'serve' | 'test'} command 构建、产物消费或直接读取源码的单测阶段。
 * @param {NodeJS.ProcessEnv | Record<string, string | undefined>} environment 可注入的进程环境。
 * @returns {{distRoot: string, viteCacheRoot: string, junitPath?: string} | undefined} 仓库外固定叶，或手工模式的 undefined。
 * @throws {Error} 环境根、项目身份、命令或构建输出所有权不能证明时抛出。
 */
export function resolveFrontendValidationPaths(
  project,
  command,
  environment = process.env
) {
  const leaves = projectLeaves[project];
  if (leaves === undefined || !supportedCommands.has(command)) {
    throw new Error('前端验证项目或阶段不受支持');
  }
  const rawEvidenceRoot = environment[FRONTEND_VALIDATION_EVIDENCE_ENVIRONMENT]?.trim();
  const rawJunitPath = environment[FRONTEND_VALIDATION_JUNIT_ENVIRONMENT]?.trim();
  if (rawEvidenceRoot === undefined || rawEvidenceRoot === '') {
    if (rawJunitPath !== undefined && rawJunitPath !== '') {
      throw new Error('前端 JUnit 输出需要受控证据根');
    }
    return undefined;
  }
  const lexicalRoot = resolve(rawEvidenceRoot);
  if (
    !isAbsolute(rawEvidenceRoot)
    || !sameFilesystemPath(rawEvidenceRoot, lexicalRoot)
    || isPathInside(lexicalRoot, repositoryRoot)
  ) {
    throw new Error('前端验证证据根必须是仓库外规范绝对路径');
  }
  const rootStatus = lstatSync(lexicalRoot);
  if (
    !rootStatus.isDirectory()
    || rootStatus.isSymbolicLink()
    || !sameFilesystemPath(realpathSync(lexicalRoot), lexicalRoot)
  ) {
    throw new Error('前端验证证据根必须是无链接真实目录');
  }
  const distRoot = resolve(lexicalRoot, leaves.dist);
  const viteCacheRoot = resolve(lexicalRoot, leaves.viteCache);
  if (
    dirname(distRoot) !== lexicalRoot
    || dirname(viteCacheRoot) !== lexicalRoot
    || distRoot === viteCacheRoot
  ) {
    throw new Error('前端验证输出必须是证据根的固定直接子叶');
  }
  if (command === 'build') {
    assertPathAbsent(distRoot, '前端验证构建输出叶必须尚不存在');
  } else if (command === 'serve') {
    validateRequiredOutputDirectory(distRoot);
  }
  validateOptionalCacheDirectory(viteCacheRoot);
  let junitPath;
  if (rawJunitPath !== undefined && rawJunitPath !== '') {
    const expectedPath = resolve(lexicalRoot, 'vitest-junit.xml');
    if (!isAbsolute(rawJunitPath) || !sameFilesystemPath(rawJunitPath, expectedPath)) {
      throw new Error('前端 JUnit 输出必须是证据根内的固定直接子叶');
    }
    if (command === 'test') {
      assertPathAbsent(expectedPath, '前端 JUnit 输出叶必须尚不存在');
    }
    junitPath = expectedPath;
  }
  return Object.freeze({ distRoot, viteCacheRoot, junitPath });
}

/** @param {string} distRoot 本轮构建输出固定叶。 */
function validateRequiredOutputDirectory(distRoot) {
  let status;
  try {
    status = lstatSync(distRoot);
  } catch (error) {
    if (error instanceof Error && 'code' in error && error.code === 'ENOENT') {
      throw new Error('前端验证消费阶段缺少本轮构建输出目录');
    }
    throw error;
  }
  if (
    !status.isDirectory()
    || status.isSymbolicLink()
    || !sameFilesystemPath(realpathSync(distRoot), distRoot)
  ) {
    throw new Error('前端验证消费输出必须是证据根内无链接真实目录');
  }
}

/** @param {string} candidate 待验证路径。 @param {string} message 已存在时的错误。 */
function assertPathAbsent(candidate, message) {
  try {
    lstatSync(candidate);
  } catch (error) {
    if (error instanceof Error && 'code' in error && error.code === 'ENOENT') {
      return;
    }
    throw error;
  }
  throw new Error(message);
}

/** @param {string} cacheRoot Vite 缓存固定叶。已存在时只能是无链接真实目录。 */
function validateOptionalCacheDirectory(cacheRoot) {
  try {
    const status = lstatSync(cacheRoot);
    if (
      !status.isDirectory()
      || status.isSymbolicLink()
      || !sameFilesystemPath(realpathSync(cacheRoot), cacheRoot)
    ) {
      throw new Error('前端验证 Vite 缓存必须是证据根内无链接真实目录');
    }
  } catch (error) {
    if (error instanceof Error && 'code' in error && error.code === 'ENOENT') {
      return;
    }
    throw error;
  }
}

/** @param {string} candidate 候选绝对路径。 @param {string} boundary 边界绝对路径。 @returns {boolean} 候选是否位于边界内。 */
function isPathInside(candidate, boundary) {
  const relation = relative(boundary, candidate);
  return relation === '' || (!relation.startsWith(`..${sep}`) && relation !== '..' && !isAbsolute(relation));
}

/** @param {string} left 左路径。 @param {string} right 右路径。 @returns {boolean} 两个绝对路径是否同一文本身份。 */
function sameFilesystemPath(left, right) {
  return process.platform === 'win32'
    ? left.toLowerCase() === right.toLowerCase()
    : left === right;
}
