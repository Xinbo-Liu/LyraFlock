/** 收集文件、问题和使用依据，将原请求的传输与回执交给上传活动。 */
import type { FormEvent } from 'react';
import { PublicUploadRights, publicRightsFromForm } from './PublicUploadRights';
import { SourceOwnership, sourceVisibilityLabel } from './SourceOwnership';
import { knowledgeSpaceLabel } from '../knowledge/knowledgeViews';
import type { KnowledgeUploadsModel } from '../knowledge/useKnowledgeUploads';
import { conversationHref } from '../shared/workspaces';
import { workbenchInputLimits } from '../api/contract.generated';
import { attachmentFileAccept } from '../api/attachmentFiles';

export function UploadVisibility({ draft }: { draft: NonNullable<KnowledgeUploadsModel['draft']> }) {
  const { scope, source } = draft;
  const visibility = source ? `新版本沿用原范围 · ${sourceVisibilityLabel(source, scope.audience_kind)}`
    : scope.audience_kind === 'organization_private' ? '组织私有 · 仅本人和管理员可见'
    : '平台公共 · 平台已认证成员可见，须提供公开使用依据';
  return <p id="upload-visibility">存入文件库 · {visibility}</p>;
}

export function UploadForm({ model }: { model: KnowledgeUploadsModel }) {
  const draft = model.draft;
  if (!draft) return null;
  const { scope, source, files } = draft;
  const invalid = model.fileIssues.some(Boolean);
  const original = draft.activityRef ? model.activities.find(value => value.operationRef === draft.activityRef) : undefined;
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    void model.submit(files, () => scope.audience_kind === 'platform_public' && !draft!.activityRef
      ? publicRightsFromForm(form) : Promise.resolve(undefined));
  }
  return <section className="upload-form" aria-label="选择上传文件">
    <div className="upload-source-context"><span>{source ? '更新资料' : '所属空间'}</span>
      <strong>{source?.source_label ?? knowledgeSpaceLabel(scope)}</strong>
      {source && <span>所属空间：{knowledgeSpaceLabel(scope)}</span>}
    </div>
    {original?.request && <p>原文件：{original.request.filename}。请重新选择同名、同大小的原文件。</p>}
    <form id="library-upload-form" onSubmit={submit}>
      <label className="upload-file-select">
        {(files.length > 0 || original) && <strong>{files.length > 1 ? `已选择 ${files.length} 份文件` : files[0]?.name ?? '重新选择原文件'}</strong>}
        <span>PNG、JPEG、PDF、DOCX、XLSX <span>每份不超过 {workbenchInputLimits.uploadFileBytes / 2 ** 20}&nbsp;MiB</span></span>
        <span className="control">{files.length ? '更换文件' : '选择文件'}</span>
        <input type="file" aria-label={original ? '重新选择原文件' : '文件'} required={!files.length} disabled={model.busy}
          multiple={!source && !original && !draft.replacementFor} accept={attachmentFileAccept}
          aria-invalid={invalid} aria-describedby={invalid ? 'upload-file-errors' : undefined}
          onChange={event => {
            if (event.target.files?.length) model.selectFiles(Array.from(event.target.files));
            event.target.value = '';
          }} />
      </label>
      {invalid && <div className="error-banner" role="alert" id="upload-file-errors">
        {model.fileIssues.map((issue, i) => issue && <p key={i}>{files[i].name}：{issue}</p>)}
        {model.fileIssues.some(issue => !issue) && <button type="button" className="control" disabled={model.busy}
          onClick={() => model.selectFiles(files.filter((_, i) => !model.fileIssues[i]))}>移除不符合要求的文件</button>}
      </div>}
      {files.length > 1 && <ol className="upload-files" aria-label="本次上传的文件">
        {files.map((file, index) => <li key={index}>{file.name}</li>)}
      </ol>}
      {files.length > 1 && (scope.audience_kind === 'organization_private' || draft.question?.trim() && draft.questionTarget !== 'all')
        && <label>本批首先上传的文件
          <select value={0} disabled={model.busy} onChange={event => {
            const first = Number(event.currentTarget.value);
            model.selectFiles([files[first], ...files.filter((_, index) => index !== first)]);
          }}>
            {files.map((file, index) => <option key={index} value={index}>{file.name}</option>)}
          </select>
        </label>}
      {files.length > 1 && scope.audience_kind === 'platform_public'
        && <p>以下公开使用依据将用于上列每份文件。</p>}
      {scope.audience_kind === 'platform_public' && !original && <PublicUploadRights disabled={model.busy}
        values={draft.rightsInputs} onFieldChange={model.setRightsInput} />}
      {!original && <label>想问什么（选填）
        <textarea className="field-control" rows={3} value={draft.question ?? ''} disabled={model.busy}
          onChange={event => model.setQuestion(event.target.value, draft.questionTarget ?? 'one')} />
      </label>}
      {draft.question?.trim() && <p className="upload-gate">{!source && scope.audience_kind === 'organization_private' && scope.usage_rule?.auto_publish_new_sources
        ? '符合本空间规则的新资料会自动发布，启用后回答。' : '请等待管理员发布，资料启用后才会回答。'}</p>}
      {draft.question?.trim() && draft.conversation && <p>{draft.conversation.id
        ? <>问题将保存在<a href={conversationHref(draft.conversation.id)}
          onClick={model.closePanel}>发起上传的对话</a>中。</> : '附带问题时创建新对话。'}</p>}
      {draft.question?.trim() && files.length > 1 && <label>提问范围
        <select value={draft.questionTarget ?? 'one'} disabled={model.busy}
          onChange={event => model.setQuestion(draft.question ?? '', event.target.value === 'all' ? 'all' : 'one')}>
          <option value="one">问这一份 · {files[0].name}</option><option value="all">问所选全部</option>
        </select>
      </label>}
      {draft.error && <p className="error-banner" role="alert">{draft.error}</p>}
    </form>
    <details className="upload-permissions"><summary>所属空间与访问权限</summary>
      {source ? <SourceOwnership source={source} audience={scope.audience_kind} />
        : <p>可见范围：{scope.audience_kind === 'organization_private' ? '仅本人和管理员，可另行分享。' : '平台已认证成员，须提供公开使用依据。'}</p>}
    </details>
    <details className="source-flow-details"><summary>上传与发布说明</summary>
      {source && <p>新版本发布前，原已启用内容继续按其权限和期限使用。</p>}
      <p>文件扫描和解析后入库，版本启用后按权限提问和查看原文。</p>
      {scope.audience_kind === 'organization_private' && !source
        ? <p>若上传时空间规则已开启自动发布，符合规则的新资料自动发布，其余由管理员核对。</p>
        : <p>此类资料由管理员在发布工作区核对。空间要求二次确认时，候选就绪后还需确认启用。</p>}
      <p>上传期间请保持页面打开。附带问题时，请等待保存完成的提示。中断后暂存保留 24 小时。</p>
    </details>
  </section>;
}
