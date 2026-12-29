/** 本地文件与授权原件共用预览器；定位只消费已经核对的原件位置。 */
import { Component, lazy, Suspense, type ReactNode } from 'react';
import type { DocumentImagePosition, ImageBounds } from '../knowledge/sourceLocation';
import { ImageDocument } from './ImageDocument';

const PdfDocument = lazy(() => import('./PdfDocument'));
const SpreadsheetDocument = lazy(() => import('./SpreadsheetDocument'));
const DocxDocument = lazy(() => import('./DocxDocument'));
const noParagraph = async () => null;

export type FilePosition = {
  page?: number; sheet?: string; row?: number; column?: number;
  wordNode?: number; wordPart?: string; wordDigest?: string; imageBounds?: ImageBounds; referenceBounds?: ImageBounds; documentImage?: DocumentImagePosition;
};

class PreviewErrorBoundary extends Component<{ children: ReactNode }, { failed: boolean }> {
  state = { failed: false };
  static getDerivedStateFromError() { return { failed: true }; }
  render() {
    return this.state.failed ? <p role="alert">文件预览失败，可下载原文件查看。</p> : this.props.children;
  }
}

export function FilePreview({ blob, url, filename, mediaType = blob.type, position = {}, readParagraph = noParagraph }: {
  blob: Blob; url: string; filename: string; mediaType?: string; position?: FilePosition;
  readParagraph?: (signal: AbortSignal) => Promise<string | null>;
}) {
  const extension = filename.toLowerCase().split('.').pop();
  return <PreviewErrorBoundary key={url}><Suspense fallback={<p role="status">正在加载预览器…</p>}>
    {mediaType.startsWith('image/') || ['png', 'jpg', 'jpeg'].includes(extension ?? '')
      ? <ImageDocument url={url} filename={filename} bounds={position.imageBounds} referenceBounds={position.referenceBounds} />
      : mediaType === 'application/pdf' || extension === 'pdf' ? <PdfDocument blob={blob} initialPage={position.page} />
      : extension === 'xlsx' || mediaType === 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        ? <SpreadsheetDocument blob={blob} initialSheet={position.sheet}
          initialRow={position.row} initialColumn={position.column} />
        : extension === 'docx' || mediaType === 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'
          ? <DocxDocument blob={blob} node={position.wordNode} wordPart={position.wordPart} digest={position.wordDigest}
            image={position.documentImage} readParagraph={readParagraph} />
          : <p>该格式不支持页面预览，请下载原文件查看。</p>}
  </Suspense></PreviewErrorBoundary>;
}
