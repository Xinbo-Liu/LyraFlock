/** 从业务工作台 OpenAPI 确定性生成 TypeScript Schema 与运行调用契约，并在 --check 模式拒绝漂移。 */

import { spawnSync } from 'node:child_process';
import { mkdtemp, readFile, rename, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import ts from 'typescript';

const webRoot = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const inputPath = resolve(webRoot, '..', 'src', 'business_workbench', 'openapi.json');
const schemaOutputPath = resolve(webRoot, 'src', 'api', 'schema.generated.ts');
const contractOutputPath = resolve(webRoot, 'src', 'api', 'contract.generated.ts');
const cliPath = resolve(webRoot, 'node_modules', 'openapi-typescript', 'bin', 'cli.js');
const checkOnly = process.argv.includes('--check');
const temporaryRoot = await mkdtemp(join(tmpdir(), 'lyraflock-business_workbench-openapi-'));
const candidatePath = join(temporaryRoot, 'schema.generated.ts');

try {
  const generated = spawnSync(process.execPath, [cliPath, inputPath, '--default-non-nullable', 'false', '--output', candidatePath], {
    cwd: webRoot,
    encoding: 'utf8',
    stdio: ['ignore', 'pipe', 'pipe']
  });
  if (generated.status !== 0) {
    throw new Error(generated.stderr || generated.stdout || '业务工作台 OpenAPI 类型生成失败');
  }
  const expectedSchema = liftRecursiveSchemas((await readFile(candidatePath, 'utf8')).replaceAll('\r\n', '\n'));
  const document = JSON.parse(await readFile(inputPath, 'utf8'));
  const expectedContract = renderRuntimeContract(document);
  if (checkOnly) {
    const [actualSchema, actualContract] = await Promise.all([
      readGeneratedFile(schemaOutputPath),
      readGeneratedFile(contractOutputPath)
    ]);
    if (actualSchema !== expectedSchema || actualContract !== expectedContract) {
      throw new Error('业务工作台 TypeScript API 类型或运行调用契约已漂移，请运行 npm run generate:api-types');
    }
    process.stdout.write('业务工作台 TypeScript API 类型和运行调用契约与 OpenAPI 一致。\n');
  } else {
    await Promise.all([
      publishGeneratedFile(schemaOutputPath, expectedSchema),
      publishGeneratedFile(contractOutputPath, expectedContract)
    ]);
    process.stdout.write('已同步业务工作台 TypeScript API 类型和运行调用契约。\n');
  }
} finally {
  await rm(temporaryRoot, { recursive: true, force: true });
}

function liftRecursiveSchemas(source) {
  // TS 不能以 components 的索引访问递归声明属性；把生成的自身引用提升为类型别名。
  // 字段和合法 JSON 形态仍来自 OpenAPI，不维护第二份类型定义。
  const file = ts.createSourceFile('schema.generated.ts', source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TS);
  const additions = [];
  const replacements = [];
  for (const statement of file.statements) {
    if (!ts.isInterfaceDeclaration(statement) || statement.name.text !== 'components') continue;
    const schemas = statement.members.find(member => member.name?.getText(file) === 'schemas');
    if (!schemas || !ts.isTypeLiteralNode(schemas.type)) continue;
    for (const member of schemas.type.members) {
      const name = member.name?.getText(file);
      if (!name || !ts.isIdentifier(member.name) || !member.type) continue;
      const self = `components["schemas"]["${name}"]`;
      const value = member.type.getText(file);
      if (!value.includes(self)) continue;
      additions.push(`export type ${name} = ${value.replaceAll(self, name)};`);
      replacements.push([member.type.getStart(file), member.type.end, name]);
    }
  }
  for (const [start, end, value] of replacements.reverse()) source = source.slice(0, start) + value + source.slice(end);
  return additions.length ? source + '\n' + additions.join('\n\n') + '\n' : source;
}

async function readGeneratedFile(path) {
  try {
    return (await readFile(path, 'utf8')).replaceAll('\r\n', '\n');
  } catch (error) {
    if (error instanceof Error && 'code' in error && error.code === 'ENOENT') return '';
    throw error;
  }
}

async function publishGeneratedFile(path, content) {
  const publishPath = `${path}.generated.tmp`;
  await writeFile(publishPath, content, 'utf8');
  await rename(publishPath, path);
}

function renderRuntimeContract(document) {
  if (typeof document !== 'object' || document === null || typeof document.paths !== 'object') {
    throw new Error('业务工作台 OpenAPI 缺少 paths');
  }
  const operations = {};
  const httpMethods = new Set(['get', 'post', 'put', 'patch', 'delete']);
  for (const [path, pathItem] of Object.entries(document.paths)) {
    if (typeof pathItem !== 'object' || pathItem === null) continue;
    for (const [method, operation] of Object.entries(pathItem)) {
      if (!httpMethods.has(method) || typeof operation !== 'object' || operation === null) continue;
      const operationId = operation.operationId;
      if (typeof operationId !== 'string' || !/^[A-Za-z_$][A-Za-z0-9_$]*$/.test(operationId)) {
        throw new Error(`业务工作台 OpenAPI operationId 不是稳定 TypeScript 标识符：${String(operationId)}`);
      }
      if (Object.hasOwn(operations, operationId)) {
        throw new Error(`业务工作台 OpenAPI operationId 重复：${operationId}`);
      }
      const parameters = {};
      for (const parameter of [...(pathItem.parameters ?? []), ...(operation.parameters ?? [])]) {
        if (typeof parameter !== 'object' || parameter === null || '$ref' in parameter) {
          throw new Error(`业务工作台 OpenAPI ${operationId} 只允许内联参数`);
        }
        const key = parameterIdentifier(parameter.name);
        if (Object.hasOwn(parameters, key)) {
          throw new Error(`业务工作台 OpenAPI ${operationId} 参数标识冲突：${key}`);
        }
        const schema = typeof parameter.schema === 'object' && parameter.schema !== null ? parameter.schema : {};
        parameters[key] = compactUndefined({
          name: parameter.name,
          in: parameter.in,
          required: parameter.required === true,
          default: schema.default,
          minimum: schema.minimum,
          maximum: schema.maximum
        });
      }
      operations[operationId] = {
        method: method.toUpperCase(),
        path,
        parameters
      };
    }
  }
  const schemas = document.components.schemas;
  function fieldLimit(field, keyword) {
    const type = (field.anyOf ?? [field]).find(option => Number.isSafeInteger(option[keyword]));
    if (!type) throw new Error(`OpenAPI 字段 ${field.title} 缺少 ${keyword} 约束`);
    return type[keyword];
  }
  const inputLimits = {
    attachmentBytes: fieldLimit(schemas.AttachmentCreate.properties.size_bytes, 'maximum'),
    attachmentPixels: fieldLimit(schemas.AttachmentCreate.properties.media_type, 'x-max-image-pixels'),
    attachmentFiles: fieldLimit(schemas.WorkbenchMessageCreate.properties.attachment_refs, 'maxItems'),
    attachmentNameCharacters: fieldLimit(schemas.AttachmentCreate.properties.filename, 'maxLength'),
    messageCharacters: fieldLimit(schemas.WorkbenchMessageCreate.properties.message_text, 'maxLength'),
    uploadFileBytes: fieldLimit(schemas.UploadRequest.properties.size_bytes, 'maximum'),
    uploadNameCharacters: fieldLimit(schemas.UploadRequest.properties.filename, 'maxLength'),
    uploadBatchSize: fieldLimit(schemas.UploadRequest.properties.batch_size, 'maximum'),
    uploadQuestionSources: fieldLimit(schemas.WorkbenchUploadSelection.properties.operation_refs, 'maxItems'),
    selectedSources: fieldLimit(schemas.ConversationMessageKnowledge.properties.source_refs, 'maxItems'),
    publicRightsText: Object.fromEntries(Object.entries(schemas.PublicUploadRights.properties)
      .filter(([, field]) => Number.isSafeInteger(field.maxLength)).map(([name, field]) => [name, field.maxLength])),
  };
  return [
    '/** 由业务工作台 OpenAPI 生成的运行调用契约；禁止手工编辑。 */',
    `export const businessWorkbenchOperations = ${JSON.stringify(operations, null, 2)} as const;`,
    `export const workbenchInputLimits = ${JSON.stringify(inputLimits, null, 2)} as const;`,
    ''
  ].join('\n');
}

function parameterIdentifier(name) {
  if (typeof name !== 'string' || name.length === 0) throw new Error('业务工作台 OpenAPI 参数缺少名称');
  const words = name.split(/[^A-Za-z0-9]+|_/).filter(Boolean);
  const identifier = words
    .map((word, index) => (index === 0 ? word.toLowerCase() : word[0].toUpperCase() + word.slice(1).toLowerCase()))
    .join('');
  return /^[A-Za-z_$][A-Za-z0-9_$]*$/.test(identifier) ? identifier : `parameter${identifier}`;
}

function compactUndefined(value) {
  return Object.fromEntries(Object.entries(value).filter(([, item]) => item !== undefined));
}
