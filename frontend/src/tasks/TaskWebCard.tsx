/** 任务授权的操作面板。会话存储只保存待核对的请求键，检索词随当前读权撤下。 */
import { useEffect, useRef, useState } from 'react';
import { BusinessWorkbenchApiError, newMessageKey, type BusinessWorkbenchApiClient, type TaskContinue, type TaskWeb } from '../api/client';
import { formatProjectTime } from '../shared/projectTime';
import { publishWorkbenchChange } from '../shared/workbenchChanges';
import type { TaskControlTarget } from './TaskControls';
import { taskError, taskIsActive } from './taskStatus';
import { TASK_RESULT_REFRESH_MS } from './taskRoundReads';
import './TaskQuestionCard.css';

type Command = 'approve' | 'skip' | 'stop';
const phases = { ready: '已选择', review: '等待确认检索词', approved: '已确认', claimed: '正在检索', closed: '已关闭' };
const reasons: Record<string, string> = {
  web_review_expired: '本次确认已过期，没有批准检索词。',
  web_approval_expired: '确认后未及时领取，检索词未发出。',
  web_skipped: '已跳过本次检索，按现有资料继续。',
  web_stopped: '已停止联网，后续检索不会发出。',
  web_local_only: '本轮仅使用现有资料。',
  web_control_only: '当前无法查看检索资料。',
  web_policy_changed: '检索配置已变化，原授权失效。',
  web_input_changed: '任务范围已变化，原授权失效。',
  web_interrupted: '本次检索中断，未确认的请求不会重发。',
  web_restored: '任务恢复后已关闭原授权。',
  deadline_exhausted: '本轮执行期限已到。'
};

function receipt(key: string, confirmed?: string | null) {
  try {
    const pending = sessionStorage.getItem(key);
    if (pending && pending === confirmed) { sessionStorage.removeItem(key); return null; }
    return pending;
  } catch { return null; }
}

function queryIssue(queries: string[]) {
  if (!queries.length) return '已删除全部检索词，可跳过并继续。';
  const seen = new Set<string>();
  for (const value of queries) {
    if (!value || value.trim() !== value || /[\p{C}\u2028\u2029]/u.test(value)) return '请删除空行、首尾空格及不可见字符。';
    if (Array.from(value).length > 160 || new TextEncoder().encode(value).length > 512) return '每条限 160 个字符、512 个 UTF-8 字节。';
    const normalized = value.normalize('NFKC').toLowerCase().replace(/\s+/gu, ' ');
    if (seen.has(normalized)) return '请删除重复的检索词。';
    if (/https?:|:\/\/|@|(?:site|domain|host|inurl)\s*:/u.test(normalized)) return '检索词不能包含网址、邮箱或指定网站的指令。';
    seen.add(normalized);
  }
  return '';
}

function Review({ web, disabled, submit }: {
  web: TaskWeb; disabled: boolean; submit: (action: Command, queries?: string[]) => void;
}) {
  const [queries, setQueries] = useState(web.queries);
  const issue = queryIssue(queries);
  return <div className="question-reply">
    {web.expires_at && <small>确认截止 <time dateTime={web.expires_at}>{formatProjectTime(web.expires_at)}</time></small>}
    {web.can_approve && <>
      <span>请检查外发内容，删除隐私、内部编号和密钥。网站范围已固定。</span>
      {queries.map((value, index) => <div className="web-query" key={index}>
        <label className="question-free-text">检索词 {index + 1}
          <textarea className="field-control" rows={2} autoComplete="off" spellCheck={false} disabled={disabled}
            value={value} onChange={event => setQueries(queries.map((item, i) => i === index ? event.target.value : item))} />
        </label>
        <button type="button" className="control control--quiet" disabled={disabled} aria-label={'删除检索词 ' + (index + 1)}
          onClick={() => setQueries(queries.filter((_, i) => i !== index))}>删除</button>
      </div>)}
      {issue && <small role="status">{issue}</small>}
    </>}
    <div className="action-row">
      {web.can_approve && <button type="button" className="control control--primary" disabled={disabled || Boolean(issue)}
        onClick={() => submit('approve', queries)}>确认并发送 {queries.length} 条</button>}
      {web.can_skip && <button type="button" className="control" disabled={disabled} onClick={() => submit('skip')}>跳过并继续</button>}
    </div>
  </div>;
}

function controlOnly(web: TaskWeb): TaskWeb {
  return { task_ref: web.task_ref, round_number: web.round_number, grant_ref: web.grant_ref,
    revision: web.revision, web_revision: web.web_revision, mode: 'review', phase: web.can_stop ? 'ready' : 'closed',
    can_stop: web.can_stop, provider: '', policy_ref: '', queries: [], sent_queries: [], pages: 0, requests: 0,
    can_approve: false, can_skip: false, can_continue_local: false, reason: 'web_control_only' };
}

export function TaskWebCard({ client, task, busy, onContinue }: {
  client: BusinessWorkbenchApiClient; task: TaskControlTarget | Pick<TaskControlTarget, 'task_ref'>; busy: boolean;
  onContinue?: (binding: NonNullable<TaskContinue['web_local_only']>) => void;
}) {
  const taskRef = task.task_ref;
  const detail = 'state' in task ? task : undefined;
  const round = detail?.round_number, state = detail?.state, conversationId = detail?.conversation_id;
  const active = !state || taskIsActive(state);
  const [expanded, setExpanded] = useState(false);
  const [web, setWeb] = useState<TaskWeb>();
  const [pending, setPending] = useState(false);
  const [request, setRequest] = useState<Command>();
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [epoch, refresh] = useState(0);
  const command = useRef<AbortController | null>(null);
  const generation = client.sessionGeneration, account = client.sessionAccount;
  const prefix = 'lyraflock-web:v1:' + JSON.stringify([account, taskRef]);
  const show = active || expanded;

  useEffect(() => {
    const reset = () => {
      command.current?.abort(); command.current = null;
      setRequest(undefined); setWeb(undefined); setNotice(''); setError('');
    };
    const visibility = () => { if (document.hidden) reset(); refresh(value => value + 1); };
    document.addEventListener('visibilitychange', visibility);
    return () => { document.removeEventListener('visibilitychange', visibility); command.current?.abort(); };
  }, [client, generation, taskRef, round]);

  useEffect(() => {
    if (!show || document.hidden) { setWeb(undefined); return; }
    const controller = new AbortController();
    const valid = () => !controller.signal.aborted && !document.hidden && generation === client.sessionGeneration;
    let timer: ReturnType<typeof setTimeout>;
    const read = async () => {
      if (!valid()) return;
      let delay = TASK_RESULT_REFRESH_MS;
      try {
        const received = await client.taskWeb(taskRef, controller.signal);
        if (!valid()) return;
        if (received.task_ref !== taskRef || (round !== undefined && received.round_number !== round)) {
          throw new Error('任务轮次已变化');
        }
        const value = round === undefined ? controlOnly(received) : received;
        const key = prefix + ':' + value.grant_ref;
        const decision = receipt(key + ':decision', value.decision_key);
        const stopping = receipt(key + ':stop', value.stop_key);
        const waiting = Boolean((decision && value.phase === 'review') || (stopping && value.can_stop));
        if (!waiting && (value.decision_key || !value.can_stop)) setNotice('');
        if (!value.can_stop && value.phase === 'closed') {
          // 失去资料读权时投影不再回显请求键。授权已关闭就无需再保留核账索引。
          receipt(key + ':stop', stopping); receipt(key + ':decision', decision);
        }
        if (waiting || value.phase === 'review') {
          const remaining = value.expires_at && Date.parse(value.expires_at) - Date.now();
          delay = remaining && remaining > 0 ? Math.min(5_000, remaining + 100) : 5_000;
        }
        setPending(waiting); setError('');
        setWeb(previous => value.provider && previous && previous.web_revision > value.web_revision ? previous : value);
      } catch (reason) {
        if (!valid()) return;
        // 短暂中断不应夺走停止入口。撤下全部资料，仅保留提交收窄命令所需的授权身份。
        const lost = reason instanceof BusinessWorkbenchApiError && [401, 403, 404, 409].includes(reason.status);
        setWeb(previous => !lost && previous?.can_stop ? controlOnly(previous) : undefined);
        setError(taskError(reason));
      }
      if (valid()) timer = setTimeout(() => void read(), delay);
    };
    void read();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [client, generation, prefix, taskRef, round, show, active, state, epoch]);

  async function submit(action: Command, queries?: string[]) {
    const stop = action === 'stop';
    if (!web || document.hidden || generation !== client.sessionGeneration
      || (!stop && (round === undefined || pending || command.current || busy || !web.approval_ref))) return;
    const key = prefix + ':' + web.grant_ref + (stop ? ':stop' : ':decision');
    const original = receipt(key);
    if (original && !stop) { refresh(value => value + 1); return; }
    const id = original ?? newMessageKey();
    try { sessionStorage.setItem(key, id); }
    catch {
      if (!stop) { setNotice('无法保存确认请求的核对信息，未发送。请恢复会话存储或停止联网。'); return; }
    }
    // 停止可随时收窄原授权。迟到的批准响应不能重新打开面板。
    command.current?.abort();
    const controller = new AbortController(); command.current = controller;
    const current = () => !controller.signal.aborted && !document.hidden && generation === client.sessionGeneration;
    setRequest(action); setNotice('');
    const base = { grant_ref: web.grant_ref, idempotency_key_ref: id };
    try {
      const value = stop ? await client.stopTaskWeb(taskRef, base, controller.signal)
        : await client.decideTaskWeb(taskRef, {
          ...base, action, round_number: web.round_number, expected_revision: web.revision, expected_web_revision: web.web_revision,
          policy_ref: web.policy_ref, approval_ref: web.approval_ref!,
          ...(web.site_ref && { site_ref: web.site_ref }), ...(action === 'approve' && { queries })
        }, controller.signal);
      if (!current()) return;
      const narrowed = stop && value.phase === 'closed' && !value.can_stop;
      if (value.task_ref !== taskRef || value.grant_ref !== web.grant_ref
        || (!narrowed && (stop ? value.stop_key : value.decision_key) !== id)) throw new Error('授权回执不匹配');
      receipt(key, id);
      // 只用操作回执核账。等待时可能已经失权，资料必须经新的读取重新确认。
      setWeb(previous => !previous || previous.web_revision > value.web_revision ? previous : controlOnly(value));
      setPending(false);
    } catch (reason) {
      if (!current()) return;
      const rejected = reason instanceof BusinessWorkbenchApiError
        && (reason.submissionState === 'not_written' || reason.status === 422);
      if (rejected) receipt(key, id);
      else setPending(true);
      setNotice(rejected ? taskError(reason) : '回执尚未确认，正在只读核对。');
      if (reason instanceof BusinessWorkbenchApiError && [401, 403, 404].includes(reason.status)) setWeb(undefined);
    } finally {
      if (current()) {
        command.current = null; setRequest(undefined); refresh(value => value + 1);
        publishWorkbenchChange({ kind: 'tasks_changed', account, conversationId, taskRef });
      }
    }
  }

  if (!show) return <button type="button" className="control control--quiet" onClick={() => setExpanded(true)}>查看网页检索记录</button>;
  return <section className="question-card" aria-label="网页检索授权">
    <div className="question-card-body question-reply">
      <strong>网页检索{web && ' · ' + (web.provider || !web.can_stop ? phases[web.phase] : '可停止')}</strong>
      {web && <>
        {web.provider && <span>{web.provider} · {web.mode === 'auto' ? '自主检索' : '确认后检索'} · {web.host || '不限站'}</span>}
        {web.phase === 'review' && web.approval_ref && (web.can_approve || web.can_skip)
          && <Review key={JSON.stringify([web.grant_ref, web.web_revision, web.approval_ref, web.can_approve])}
            web={web} disabled={busy || pending || Boolean(request)} submit={submit} />}
        {web.reason && reasons[web.reason] && <span>{reasons[web.reason]}</span>}
        {web.provider && <details>
          <summary>已登记 {web.requests} 次请求，采用 {web.pages} 页正文</summary>
          {web.phase !== 'review' && web.queries.length > 0 && <><p>
            {web.mode === 'review' && (!web.decision_key || web.reason === 'web_skipped') ? '未批准的提案' : '定稿词'}</p>
            <ol>{web.queries.map((query, index) => <li key={index}>{query}</li>)}</ol></>}
          {web.sent_queries.length > 0 && <><p>登记词，登记不代表服务商已收到或计费。</p>
            <ol>{web.sent_queries.map((query, index) => <li key={index}>{query}</li>)}</ol></>}
        </details>}
        {web.can_stop && <div>
          <button className="control control--quiet control--danger" type="button" disabled={request === 'stop'}
            onClick={() => void submit('stop')}>停止联网</button>
          <small>已放行的请求可能仍在途中。停止不会唤醒等待中的任务。</small>
        </div>}
        {web.can_continue_local && onContinue && <button type="button" className="control" disabled={busy || Boolean(request)}
          onClick={() => onContinue({ grant_ref: web.grant_ref, expected_web_revision: web.web_revision })}>仅用现有资料继续，不再联网</button>}
      </>}
      {notice && <span role="status">{notice}</span>}
      {error && <span role="alert">{error}</span>}
      {!web && !error && <span role="status">正在核对联网授权…</span>}
      {pending && <span role="status">原请求尚未确认，不会自动补发。</span>}
      <div className="action-row">
        {(pending || error) && <button type="button" className="control" onClick={() => refresh(value => value + 1)}>重新核对联网授权</button>}
        {!active && <button type="button" className="control control--quiet" onClick={() => setExpanded(false)}>收起网页检索记录</button>}
      </div>
    </div>
  </section>;
}
