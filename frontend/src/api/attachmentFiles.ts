/** 共用文件格式映射，按会话和知识库各自的原名、容量规则核对待上传文件。 */
import type { components } from './schema.generated';
import { workbenchInputLimits } from './contract.generated';
import { BusinessWorkbenchApiError } from './responseErrors';

type AttachmentMediaType = components['schemas']['AttachmentCreate']['media_type'];
const extensions = {
  'image/png': ['png'], 'image/jpeg': ['jpg', 'jpeg'], 'application/pdf': ['pdf'],
  'application/vnd.openxmlformats-officedocument.wordprocessingml.document': ['docx'],
  'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet': ['xlsx']
} as const satisfies Record<AttachmentMediaType, readonly string[]>;
const mediaTypes = Object.keys(extensions) as AttachmentMediaType[];
const byExtension = new Map<string, AttachmentMediaType>(
  mediaTypes.flatMap(type => extensions[type].map(suffix => [suffix, type] as const))
);
const suffixes = Array.from(byExtension.keys(), extension => `.${extension}`);
export const attachmentFileAccept = suffixes.join(',');
const checkedFiles = new WeakSet<File>();

/** 知识库保留原名，不能用剪贴板的 MIME 类型补全或改写文件后缀。 */
export function knowledgeFileIssue(file: File): string | undefined {
  const dot = file.name.lastIndexOf('.');
  if (dot < 1 || !byExtension.has(file.name.slice(dot + 1).toLowerCase()))
    return '格式不受支持，请更换为上方列出的文件格式。';
  if (/[/\\\p{Cc}]/u.test(file.name) || Array.from(file.name).length > workbenchInputLimits.uploadNameCharacters)
    return `请去掉路径和控制字符，文件名最多 ${workbenchInputLimits.uploadNameCharacters} 个字符。`;
  if (!file.size) return '文件为空，请重新选择有内容的文件。';
  if (file.size > workbenchInputLimits.uploadFileBytes)
    return `单份文件不能超过 ${workbenchInputLimits.uploadFileBytes / 2 ** 20} MiB，请压缩或拆分。`;
}

export function prepareAttachmentFile(file: File): File {
  let filename = file.name.trim();
  const dot = filename.lastIndexOf('.');
  const fromName = dot >= 0 ? byExtension.get(filename.slice(dot + 1).toLowerCase()) : undefined;
  const mime = file.type.toLowerCase();
  const fromMime = mediaTypes.find(type => type === mime);
  const mediaType = fromName ?? fromMime;
  if (!mediaType || (mime && mime !== 'application/octet-stream' && !fromMime)) {
    throw new BusinessWorkbenchApiError(`文件格式不受支持，请改用 ${suffixes.join('、')}。`);
  }
  if (fromName && fromMime && fromName !== fromMime) throw new BusinessWorkbenchApiError('文件名后缀与文件类型不一致，请检查后重新添加。');
  if (file.size < 1) throw new BusinessWorkbenchApiError('文件内容为空或无法读取，请通过文件选择器重新添加。');
  if (file.size > workbenchInputLimits.attachmentBytes) {
    throw new BusinessWorkbenchApiError(`单个附件不能超过 ${workbenchInputLimits.attachmentBytes / 1024 ** 2} MiB，请压缩文件或拆分后重新添加。`);
  }
  if (!fromName) {
    filename = `${filename || (mediaType.startsWith('image/') ? '剪贴板图片' : '附件')}.${extensions[mediaType][0]}`;
  }
  if (/[/\\\x00-\x1f\x7f]/.test(filename)) throw new BusinessWorkbenchApiError('文件名不能包含路径分隔符或控制字符，请重命名后重新添加。');
  if (Array.from(filename).length > workbenchInputLimits.attachmentNameCharacters) {
    throw new BusinessWorkbenchApiError(`文件名不能超过 ${workbenchInputLimits.attachmentNameCharacters} 个字符，请缩短后重新添加。`);
  }
  return file.name === filename && file.type === mediaType ? file
    : new File([file], filename, { type: mediaType, lastModified: file.lastModified });
}

export function prepareAttachmentSelection(files: readonly File[], existingCount: number) {
  const limit = workbenchInputLimits.attachmentFiles;
  if (existingCount + files.length > limit) {
    return { issue: { message: `每条消息最多附带 ${limit} 份文件，请移除部分附件或分条发送。` } };
  }
  const prepared: File[] = [];
  for (const file of files) {
    try { prepared.push(prepareAttachmentFile(file)); }
    catch (reason) { return { issue: attachmentFailure(file.name || '未命名附件', reason, '无法添加附件，请重新选择文件。') }; }
  }
  return { files: prepared };
}

/** JPEG 的长度字段允许跳过大段 EXIF，浏览器无需解码原图。 */
async function checkImageHeader(file: File): Promise<void> {
  const invalid = () => new BusinessWorkbenchApiError('图片头部无效或与所选格式不符，请重新导出为 PNG 或 JPEG 后添加。');
  let start = 0, bytes = new DataView(await file.slice(0, file.type === 'image/png' ? 33 : 4096).arrayBuffer());
  let width = 0, height = 0;
  if (file.type === 'image/png') {
    if (bytes.byteLength < 33 || bytes.getUint32(0) !== 0x89504e47 || bytes.getUint32(4) !== 0x0d0a1a0a
      || bytes.getUint32(8) !== 13 || bytes.getUint32(12) !== 0x49484452) throw invalid();
    // PNG 的 IHDR 校验覆盖块名及数据，与服务端读取相同的 17 字节。
    let crc = 0xffffffff;
    for (let offset = 12; offset < 29; offset++) {
      crc ^= bytes.getUint8(offset);
      for (let bit = 0; bit < 8; bit++) crc = (crc >>> 1) ^ ((crc & 1) ? 0xedb88320 : 0);
    }
    if ((~crc >>> 0) !== bytes.getUint32(29)) throw invalid();
    width = bytes.getUint32(16); height = bytes.getUint32(20);
  } else {
    if (bytes.byteLength < 2 || bytes.getUint16(0) !== 0xffd8) throw invalid();
    for (let pos = 2; pos < file.size;) {
      if (pos + 9 > start + bytes.byteLength) {
        start = pos;
        bytes = new DataView(await file.slice(start, start + 4096).arrayBuffer());
      }
      const i = pos - start;
      if (bytes.byteLength < i + 2 || bytes.getUint8(i) !== 0xff) throw invalid();
      const marker = bytes.getUint8(i + 1);
      if (marker === 0xff) { pos++; continue; }
      if (marker === 0x01) { pos += 2; continue; }
      if (marker >= 0xd0 && marker <= 0xda || bytes.byteLength < i + 4) throw invalid();
      const length = bytes.getUint16(i + 2);
      if (length < 2 || pos + 2 + length > file.size) throw invalid();
      if (marker >= 0xc0 && marker <= 0xc2) {
        if (length < 8 || bytes.byteLength < i + 9) throw invalid();
        height = bytes.getUint16(i + 5); width = bytes.getUint16(i + 7);
        break;
      }
      pos += 2 + length;
    }
  }
  if (!width || !height) throw invalid();
  if (width * height > workbenchInputLimits.attachmentPixels) {
    throw new BusinessWorkbenchApiError(`图片为 ${width} × ${height} 像素，超过单图 ${workbenchInputLimits.attachmentPixels / 10000} 万像素上限。请降低分辨率或拆成多张图片后重新添加。`);
  }
}

export async function validateAttachmentHeader(file: File): Promise<void> {
  if (checkedFiles.has(file)) return;
  if (file.type.startsWith('image/')) await checkImageHeader(file);
  else {
    const signature = file.type === 'application/pdf' ? '%PDF-' : 'PK\x03\x04';
    if (await file.slice(0, signature.length).text() !== signature) {
      throw new BusinessWorkbenchApiError('文件内容与所选格式不符，请确认文件格式并重新导出后添加。');
    }
  }
  checkedFiles.add(file);
}

export function attachmentFailure(filename: string, reason: unknown, fallback: string) {
  if (!(reason instanceof BusinessWorkbenchApiError)) return { filename, message: fallback };
  const field = reason.fieldErrors.field;
  const detail = Object.hasOwn(reason.fieldErrors, field) && reason.fieldErrors[field];
  return { filename, message: detail || reason.message, trace: reason.traceId };
}

/** 整批通过本地校验后才能写入服务端。已核对的 File 随草稿回收，重试无需再读文件头。 */
export async function firstAttachmentIssue(files: readonly ({ key: string } & (
  { file: File } | { file?: never; filename: string }
))[]) {
  for (const entry of files) {
    if (!entry.file) return { fileKey: entry.key, filename: entry.filename, message: '原附件只能在原对话中使用，请移除后再发送。' };
    try { await validateAttachmentHeader(entry.file); }
    catch (reason) { return { fileKey: entry.key, ...attachmentFailure(entry.file.name, reason, '无法读取本地文件，请重新选择后发送。') }; }
  }
  return null;
}
