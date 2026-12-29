/** 待提交图片只在浏览器预览；追加和移除交给批次页面统一维护提交身份。 */
import { useEffect, useRef, useState, type ReactNode } from 'react';
import type { OcrQuota } from '../api/client';
import { HelpPopover } from '../shared/HelpPopover';
import { Icon } from '../shared/Icon';

function PendingImage({ file }: { file: File }) {
  const [url, setUrl] = useState('');
  useEffect(() => {
    const value = URL.createObjectURL(file); setUrl(value);
    return () => URL.revokeObjectURL(value);
  }, [file]);
  return <img src={url || undefined} alt="" />;
}

function isAccepted(file: File, quota: OcrQuota) {
  return quota.media_types.includes(file.type) && file.size > 0 && file.size <= quota.max_image_bytes;
}

export function OcrReplacement({ name, quota, onSelect }: {
  name: string; quota: OcrQuota; onSelect: (file: File) => void;
}) {
  const input = useRef<HTMLInputElement>(null);
  const [error, setError] = useState('');
  return <div className="help-label">
    <button className="control" type="button" onClick={() => input.current?.click()}>单独重选图片</button>
    <input ref={input} type="file" hidden aria-label={`重新选择 ${name}`} accept={quota.media_types.join(',')}
      onChange={event => {
        const file = event.target.files?.[0];
        event.target.value = '';
        if (!file) return;
        if (!isAccepted(file, quota)) { setError('格式或大小不符合当前上传限制。'); return; }
        onSelect(file);
      }} />
    <HelpPopover label="重选图片说明">提交时将新建批次，原批次保留。</HelpPopover>
    {error && <p className="error-banner" role="alert">{error}</p>}
  </div>;
}

export function OcrUpload({ files, quota, disabled, onChange, settings, children }: {
  files: File[]; quota: OcrQuota | null; disabled: boolean; onChange: (files: File[]) => void; settings: ReactNode; children: ReactNode;
}) {
  const input = useRef<HTMLInputElement>(null);
  const [error, setError] = useState('');
  const [dragging, setDragging] = useState(false);
  function append(incoming: File[]) {
    if (disabled || !quota || !incoming.length) return;
    if (files.length + incoming.length > quota.max_images) {
      setError(`每批最多 ${quota.max_images} 张，请减少本次选择的图片。`); return;
    }
    const invalid = incoming.find(file => !isAccepted(file, quota));
    if (invalid) { setError(`${invalid.name}：格式或大小不符合当前上传限制。`); return; }
    setError(''); onChange([...files, ...incoming]);
  }
  return <section className="ocr-upload-panel" aria-label="新建识别">
    <div className="section-heading"><h2>新建识别</h2>{files.length > 0 && <span>{files.length} 张待提交</span>}</div>
    {settings}
    <div className={`ocr-drop-zone${dragging ? ' is-dragging' : ''}`}
      onDragOver={event => { event.preventDefault(); if (!disabled) setDragging(true); }}
      onDragLeave={event => { if (!event.currentTarget.contains(event.relatedTarget as Node | null)) setDragging(false); }}
      onDrop={event => { event.preventDefault(); setDragging(false); append(Array.from(event.dataTransfer.files)); }}>
      <button type="button" className="control" disabled={disabled || !quota} onClick={() => input.current?.click()}>选择图片</button>
      <p>也可以将图片拖到这里</p>
      {quota && <div className="help-label">
        <span className="muted">{quota.media_types.map(media => media.replace('image/', '').toUpperCase()).join(' / ')}</span>
        <HelpPopover label="上传限制">每批最多 {quota.max_images} 张，单张最多 {quota.max_image_bytes / 1024 ** 2} MiB、
          {quota.max_pixels / 10000} 万像素。容量包含回收站和预留空间。</HelpPopover>
      </div>}
      <input ref={input} className="visually-hidden" aria-label="选择图片" type="file" tabIndex={-1}
        accept={quota?.media_types.join(',')} multiple disabled={disabled || !quota}
        onChange={event => { append(Array.from(event.target.files ?? [])); event.target.value = ''; }} />
    </div>
    {error && <p className="error-banner" role="alert">未添加图片 · {error}</p>}
    {files.length > 0 && <ul className="ocr-pending-images">{files.map((file, index) => <li key={index}>
      <PendingImage file={file} /><span title={file.name}>{file.name}</span>
      <button type="button" className="control control--quiet control--icon" disabled={disabled} aria-label={`移除 ${file.name}`}
        onClick={() => { setError(''); onChange(files.filter((_, position) => position !== index)); }}><Icon name="close" /></button>
    </li>)}</ul>}
    {children}
  </section>;
}
