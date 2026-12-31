/** 联网选择只在当前输入区有效，不存为个人偏好，也不跟随会话或预填草稿。 */
import { useLayoutEffect, useState } from 'react';
import type { AgentConfiguration, ConversationTaskControl, MessageWeb, WebCapabilities } from '../api/client';

type Consent = { owner: string; scope: string; web: MessageWeb; host?: string; provider: string; replaceVersion?: string };

// 输入区只预警明确的主机限定。实际外发范围由服务端按用户选择核对。
const hostPattern = '`?(?:https?://)?((?:[a-z0-9-]+\\.)+[a-z][a-z0-9-]*)`?';
const siteDirective = new RegExp(
  '`[^`]*`|(?:(不要|不|无需|非|别|禁止|排除)\\s*)?' +
  '((?<![a-z0-9_-])site\\s*:|仅限|只在|仅在|只查|仅查|只从|仅从|限于)(?:\\s*:)?\\s*' + hostPattern, 'gu');
const nextSite = new RegExp('^\\s*[、,和或及]\\s*' + hostPattern, 'u');
const searchContext = /^\s*(?:(?:[上内中]\s*)?(?:搜|查|检索|取证|找|核|验证|获取|阅读)|[、,和或及。!？?]|$)/u;

function conflictsWithSite(question: string, host?: string): boolean {
  const text = question.normalize('NFKC').toLowerCase();
  for (const match of text.matchAll(siteDirective)) {
    if (match[1] || !match[3]) continue;
    let rest = text.slice(match.index + match[0].length);
    if (['只在', '仅在'].includes(match[2]) && !match[0].includes('://') && !searchContext.test(rest)) continue;
    if (match[3] !== host) return true;
    for (let next = rest.match(nextSite); next; next = rest.match(nextSite)) {
      if (next[1] !== host) return true;
      rest = rest.slice(next[0].length);
    }
  }
  return false;
}

export function useWebSelection({ owner, scope, access, capabilities, control, version, selectedTask,
  disabled, needsChoice, onToggle, question = '' }: {
  owner: string; scope: string; access: AgentConfiguration['web_access']; capabilities?: WebCapabilities | null;
  control?: ConversationTaskControl | null; version?: string; selectedTask?: string; disabled: boolean;
  needsChoice?: boolean; onToggle?: (enabled: boolean) => void; question?: string;
}) {
  const [choice, setChoice] = useState<Consent>();
  const active = choice?.owner === owner ? choice : undefined;
  const consume = () => setChoice(undefined);
  const clear = () => { consume(); if (needsChoice) onToggle?.(false); };
  const reselect = needsChoice && !active;
  const canReview = capabilities?.review && (access === 'review' || access === 'auto');
  const canAuto = canReview && access === 'auto' && capabilities?.auto;
  const web = active?.web;
  const target = control?.current_task ?? control?.unresolved_tasks?.find(item => item.task_ref === selectedTask);
  const sites = capabilities?.sites ?? [];
  const stale = active && (scope !== active.scope || !canReview || (web?.mode === 'auto' && !canAuto)
    || active.provider !== capabilities?.provider || web?.policy_ref !== capabilities?.policy_ref
    || (web?.site_ref && !sites.some(site => site.site_ref === web.site_ref && site.host === active.host)));
  // 跨会话直接丢弃。资料或范围发生变化后即使切换回原值，也要重新选择。
  useLayoutEffect(() => {
    if (choice && !active) consume();
    else if (active && stale && active.scope !== '') setChoice({ ...active, scope: '' });
  }, [active, choice, stale]);
  const blocked = reselect ? '原联网选择已失效，请重新选择外发方式或明确关闭网页检索。'
    : !web ? '' : stale ? '资料、模型或可用范围已变化，请关闭网页检索后重新选择。'
    : conflictsWithSite(question, active?.host) ? '提问限定了网站，请选择与要求一致的单个网站，或调整提问。'
    : !version || control?.unavailable ? '无法核对当前前台任务，请刷新会话或关闭网页检索。'
    : control?.unresolved_tasks?.length && !target ? '请先选择要替代的历史任务，或关闭网页检索。'
    : target && active?.replaceVersion !== version ? '发送将替代当前前台任务，请先确认。' : '';
  function select(mode: string, siteRef?: string | null) {
    if (!capabilities || (mode !== 'review' && mode !== 'auto')) { clear(); return; }
    const site = sites.find(item => item.site_ref === siteRef);
    if (siteRef && !site) return;
    if (!needsChoice) onToggle?.(true);
    setChoice({ owner, scope, provider: capabilities.provider, host: site?.host,
      web: { mode, policy_ref: capabilities.policy_ref, ...(site && { site_ref: site.site_ref }) } });
  }
  const settings = !canReview && !active && !reselect ? null :
    <fieldset className="web-selection" aria-label="本条网页检索" disabled={disabled}>
      <legend>网页检索</legend>
      {stale || !canReview ? <button className="control" type="button" onClick={clear}>关闭网页检索</button> : <>
        <label>外发方式
          <select className="field-control" value={web?.mode ?? (reselect ? 'choose' : 'off')} onChange={event => select(event.target.value, web?.site_ref)}>
            {reselect && <option value="choose" disabled>请重新选择</option>}
            <option value="off">关闭</option>
            <option value="review">确认检索词后发送</option>
            {canAuto && <option value="auto">本任务自主检索</option>}
          </select>
        </label>
        {web && sites.length > 0 && <label>网站范围
          <select className="field-control" value={web.site_ref ?? ''} onChange={event => select(web.mode, event.target.value)}>
            <option value="">不限站</option>
            {sites.map(site => <option key={site.site_ref} value={site.site_ref}>仅 {site.host}</option>)}
          </select>
        </label>}
        {web && active && <>
          <p>{active.provider} 接收检索词{web.site_ref ? '和指定主机名' : ''}，不接收原文件。全任务最多 3 次请求。
            {web.mode === 'auto' ? '可根据后续网页调整检索词，不再逐次确认。' : '首次外发前可编辑、删除或跳过整批检索词。'}</p>
          <p>可从问题、可读历史、知识库及获准附件中提炼短词。{capabilities?.notice || '服务商可能留存检索词，关闭页面不会停止任务。'}
            {web.site_ref && '限定采用的来源，无法保证服务商只访问该站。'}</p>
          <p>本条以前台任务执行，暂停 MCP。其他模型和工具的数据处理方式不变。</p>
          {target && <label className="checkbox-field">
            <input type="checkbox" checked={Boolean(version && active.replaceVersion === version)}
              onChange={event => setChoice({ ...active, replaceVersion: event.target.checked ? version : undefined })} />
            发送时结束当前前台任务「{target.goal}」
          </label>}
        </>}
      </>}
    </fieldset>;
  const label = stale || reselect ? '网页检索 · 待重新选择' : active
    ? [active.provider, web?.mode === 'auto' ? '自主检索' : '确认后检索', active.host ?? '不限站', '暂停 MCP'].join(' · ') : '';
  return { web, settings, blocked, label, target, clear, consume };
}
