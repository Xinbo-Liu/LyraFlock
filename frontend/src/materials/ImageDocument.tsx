/** 图片与引用区域共用缩放坐标；区域只接收已经确认属于该图片的位置。 */
import { useState } from 'react';
import type { ImageBounds } from '../knowledge/sourceLocation';
import { DocumentViewport } from './DocumentViewport';
import './AttachmentPreview.css';

function region([left, top, right, bottom]: ImageBounds, reference = false) {
  return <span className={reference ? 'file-image-region file-image-region--reference' : 'file-image-region'}
    aria-label={reference ? '参照区域' : '当前引用区域'} style={{
      left: `${left / 10}%`, top: `${top / 10}%`,
      width: `${(right - left) / 10}%`, height: `${(bottom - top) / 10}%`,
    }} />;
}

export function ImageDocument({ url, filename, bounds, referenceBounds }: {
  url: string; filename: string; bounds?: ImageBounds; referenceBounds?: ImageBounds;
}) {
  const [failed, setFailed] = useState(false);
  return <section aria-label="图片原件">
    {failed ? <p role="alert">图片预览失败，可下载原文件查看。</p> : <DocumentViewport label="原图">
        <img alt={filename} src={url} onError={() => setFailed(true)} />
        {bounds && region(bounds)}
        {bounds && referenceBounds && region(referenceBounds, true)}
    </DocumentViewport>}
  </section>;
}
