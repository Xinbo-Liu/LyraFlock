/** 公共资料在导入前确认公开依据；不借私有空间默认声明推定平台分享权利。 */
import type { UploadRequest } from '../api/client';
import { PROJECT_TIME_LABEL } from '../shared/projectTime';
import { workbenchInputLimits } from '../api/contract.generated';

export function PublicUploadRights({ disabled, values = {}, onFieldChange }: { disabled: boolean;
  values?: Record<string, string>; onFieldChange?: (name: string, value: string) => void }) {
  function textField(name: keyof typeof workbenchInputLimits.publicRightsText, label: string) {
    const limit = workbenchInputLimits.publicRightsText[name];
    return <label>{label}<input name={name} defaultValue={values[name]} required pattern={`[\\s\\S]{1,${limit}}`}
      title={`最多 ${limit} 个字符`} /></label>;
  }
  return <fieldset className="upload-rights" disabled={disabled} onChange={event => {
    const field = event.target;
    if (field instanceof HTMLInputElement || field instanceof HTMLSelectElement)
      onFieldChange?.(field.name, field instanceof HTMLInputElement && field.type === 'checkbox' && !field.checked ? '' : field.value);
  }}><legend>公共资料的公开使用依据</legend>
    <label>依据类型<select name="basis_kind" defaultValue={values.basis_kind ?? 'publication_terms'}>
      <option value="publication_terms">公开发布条款</option><option value="license">许可</option>
      <option value="contract">合同</option><option value="owner_permission">权利人授权</option>
    </select></label>
    {textField('evidence_location', '依据位置')}
    <label className="upload-digest">依据 SHA-256<input name="evidence_digest" defaultValue={values.evidence_digest} required pattern="sha256:[0-9a-f]{64}"
      placeholder="sha256:…" /></label>
    {textField('provider_ref', '资料提供方')}
    {textField('content_owner_ref', '内容负责人')}
    <fieldset className="upload-window"><legend>使用期限（上海时间）</legend>
      <label>许可生效时间<input name="rights_valid_from" defaultValue={values.rights_valid_from} type="datetime-local" required /></label>
      <label>许可截止时间（未约定可留空）<input name="rights_valid_until" defaultValue={values.rights_valid_until} type="datetime-local" /></label>
      <label>本次使用截止时间<input name="rights_expires_at" defaultValue={values.rights_expires_at} type="datetime-local" required /></label>
    </fieldset>
    <details className="usage-note">
      <summary>如何填写使用期限</summary>
      <p>时间按{PROJECT_TIME_LABEL}解释。使用截止时间须晚于许可生效时间，且不能超过许可截止时间。</p>
    </details>
    <label><input name="platform_sharing_confirmed" defaultChecked={values.platform_sharing_confirmed === 'on'} type="checkbox" required />
      已核对授权依据，允许平台认证成员共享、演示及使用智能助手处理本资料。</label>
  </fieldset>;
}

export async function publicRightsFromForm(form: HTMLFormElement): Promise<NonNullable<UploadRequest['public_rights']>> {
  const values = new FormData(form);
  function text(name: string) {
    const value = values.get(name);
    if (typeof value !== 'string' || !value.trim()) throw new Error('请完整填写公共资料的使用依据。');
    return value.trim();
  }
  const basis = text('basis_kind');
  if (!['license', 'contract', 'owner_permission', 'publication_terms'].includes(basis)
      || values.get('platform_sharing_confirmed') !== 'on') throw new Error('请明确确认平台公开分享许可。');
  const details = {
    basis_kind: basis as NonNullable<UploadRequest['public_rights']>['basis_kind'],
    evidence_digest: text('evidence_digest'), evidence_location: text('evidence_location'),
    provider_ref: text('provider_ref'), content_owner_ref: text('content_owner_ref')
  };
  const from = text('rights_valid_from'), expires = text('rights_expires_at'), until = values.get('rights_valid_until');
  const { fromProjectDateTimeLocal, projectExpiryAfterStart } = await import('../shared/projectTimeInput');
  const validFrom = fromProjectDateTimeLocal(from), expiresAt = fromProjectDateTimeLocal(expires);
  const validUntil = typeof until === 'string' && until.trim() ? fromProjectDateTimeLocal(until.trim()) : null;
  if (!projectExpiryAfterStart(expiresAt, validFrom)) throw new Error('本次使用截止时间应晚于许可生效时间。');
  if (validUntil && projectExpiryAfterStart(expiresAt, validUntil)) throw new Error('本次使用截止时间不能超过许可截止时间。');
  return { ...details, rights_valid_from: validFrom, rights_valid_until: validUntil,
    rights_expires_at: expiresAt, platform_sharing_confirmed: true };
}
