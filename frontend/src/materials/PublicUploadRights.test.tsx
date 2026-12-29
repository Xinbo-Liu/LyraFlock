/** 公共使用期限以同一上海墙钟解释，并保留许可截止与本次使用截止的区别。 */
// @vitest-environment jsdom
import { renderToStaticMarkup } from 'react-dom/server';
import { afterEach, expect, it, vi } from 'vitest';
import { PublicUploadRights, publicRightsFromForm } from './PublicUploadRights';
import { workbenchInputLimits } from '../api/contract.generated';

afterEach(() => { vi.unstubAllEnvs(); });

const values = {
  basis_kind: 'publication_terms', evidence_digest: `sha256:${'a'.repeat(64)}`,
  evidence_location: 'fixture:公开条款', provider_ref: '资料提供方', content_owner_ref: '内容负责人',
  rights_valid_from: '2026-01-01T09:00', rights_valid_until: '2026-12-31T18:00',
  rights_expires_at: '2026-12-31T18:00', platform_sharing_confirmed: 'on'
};

function form(overrides: Partial<typeof values> = {}) {
  const result = document.createElement('form');
  for (const [name, value] of Object.entries({ ...values, ...overrides })) {
    // 直接覆盖表单值，确认转换器也拒绝浏览器输入约束之外的非法时间。
    const input = document.createElement('input'); input.name = name; input.value = value; result.append(input);
  }
  return result;
}

it.each(['UTC', 'Asia/Shanghai', 'America/Los_Angeles'])('浏览器位于 %s 时三个期限仍转换为相同上海时刻', async zone => {
  vi.stubEnv('TZ', zone);
  expect(await publicRightsFromForm(form())).toEqual({
    basis_kind: values.basis_kind, evidence_digest: values.evidence_digest, evidence_location: values.evidence_location,
    provider_ref: values.provider_ref, content_owner_ref: values.content_owner_ref, platform_sharing_confirmed: true,
    rights_valid_from: '2026-01-01T01:00:00.000000Z', rights_valid_until: '2026-12-31T10:00:00.000000Z',
    rights_expires_at: '2026-12-31T10:00:00.000000Z'
  });
});

it('许可未约定截止时可留空，本次使用仍有明确期限', async () => {
  expect(await publicRightsFromForm(form({ rights_valid_until: '' }))).toMatchObject({
    rights_valid_until: null, rights_expires_at: '2026-12-31T10:00:00.000000Z'
  });
});

it.each([
  { label: '不存在的日历日期', rights_valid_from: '2026-02-30T09:00' },
  { label: '上海夏令时空缺', rights_valid_from: '1991-04-14T02:30' },
  { label: '上海夏令时重复', rights_valid_from: '1991-09-15T01:30' }
])('拒绝$label，不能改用浏览器自动校正的时刻', async ({ rights_valid_from }) => {
  await expect(Promise.resolve().then(() => publicRightsFromForm(form({ rights_valid_from })))).rejects.toThrow(RangeError);
});

it.each([
  { label: '本次截止等于生效时间', rights_expires_at: values.rights_valid_from, rights_valid_until: values.rights_valid_until },
  { label: '本次截止早于生效时间', rights_expires_at: '2025-12-31T18:00', rights_valid_until: values.rights_valid_until },
  { label: '本次截止超过许可截止', rights_expires_at: values.rights_expires_at, rights_valid_until: '2026-12-30T18:00' }
])('拒绝$label', async ({ rights_expires_at, rights_valid_until }) => {
  await expect(Promise.resolve().then(() => publicRightsFromForm(form({ rights_expires_at, rights_valid_until })))).rejects.toThrow();
});

it('公共期限输入明确标注上海时间，内容负责人仍与授权依据分开', () => {
  const host = document.createElement('div');
  host.innerHTML = renderToStaticMarkup(<PublicUploadRights disabled={false} />);
  const dates = [...host.querySelectorAll<HTMLInputElement>('input[type="datetime-local"]')];
  expect(dates.map(input => input.closest('label')?.textContent))
    .toEqual(['许可生效时间', '许可截止时间（未约定可留空）', '本次使用截止时间']);
  expect(dates.map(input => input.required)).toEqual([true, false, true]);
  for (const input of dates) expect(input.closest('fieldset')?.querySelector('legend')?.textContent).toBe('使用期限（上海时间）');
  expect(host.textContent).toContain('Asia/Shanghai');
  expect(host.textContent).toContain('内容负责人');
  const owner = host.querySelector<HTMLInputElement>('[name="content_owner_ref"]')!;
  owner.value = '𠮷'.repeat(workbenchInputLimits.publicRightsText.content_owner_ref);
  expect(owner.checkValidity()).toBe(true);
  owner.value += '甲';
  expect(owner.checkValidity()).toBe(false);
});
