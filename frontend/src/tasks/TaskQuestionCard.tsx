/** 追问在原卡片中作答；已受理记录只读，折叠不改变任务状态。 */
import { useEffect, useId, useRef, useState } from 'react';
import type { BusinessWorkbenchApiClient, TaskRound } from '../api/client';
import { attachmentFileAccept } from '../api/attachmentFiles';
import { Icon } from '../shared/Icon';
import { MarkdownText } from '../shared/MarkdownText';
import { formatProjectTime } from '../shared/projectTime';
import { useQuestionAnswer } from './useQuestionAnswer';
import './TaskQuestionCard.css';

export function TaskQuestionCard({ client, conversationId, taskRef, round, visible, replyEnabled = true }: {
  client: BusinessWorkbenchApiClient; conversationId: string; taskRef: string; round: TaskRound | null; visible: boolean;
  replyEnabled?: boolean;
}) {
  const answer = useQuestionAnswer(client, conversationId, taskRef, round, visible);
  const [open, setOpen] = useState(!round?.question_answer);
  const name = useId();
  const heading = useRef<HTMLButtonElement>(null);
  const response = round?.question_answer;
  const presented = useRef({ step: round?.question_step_ref, accepted: response?.accepted_round_number });
  const selected = response ? response.selected_option_id ?? null : answer.draft?.optionId ?? null;
  const options = round?.question_options ?? [];
  // 授权选项由宿主签发。这里只控制表单呈现，授权范围由服务端验证。
  const fileAccess = options.length > 0 && options.every(option => option.option_id.startsWith('file_access_'));
  // 核查项和文档标题沿用原文，避免 Markdown 链接隐藏选项之间的差异。
  const scopeConfirmation = options.length > 0 && options.every(option =>
    option.option_id.startsWith('check_change_') || option.option_id.startsWith('document_change_'));
  const ended = round?.state === 'cancelled';
  const label = options.find(option => option.option_id === selected)?.label;
  useEffect(() => {
    if (round?.question_step_ref && (presented.current.step !== round.question_step_ref
      || presented.current.accepted !== response?.accepted_round_number)) {
      presented.current = { step: round.question_step_ref, accepted: response?.accepted_round_number };
      setOpen(!response);
    }
  }, [round?.question_step_ref, response?.accepted_round_number]);
  const showEditor = answer.canAnswer && replyEnabled;
  const editable = showEditor && !answer.busy && !answer.pending;
  if (!round?.question) return answer.pending ? <section className="question-card question-card-body" aria-label="补答核对">
    <p role="status">第 {answer.pending.interaction.round_number} 轮原补答结果尚未确认。</p>
    <button className="control" disabled={answer.busy} onClick={() => void answer.submit()}>核对原补答</button>
    <button className="control" disabled={answer.busy} onClick={answer.endReconciliation}>
      {ended ? '结束核对' : '结束核对并重新填写'}</button>
    {answer.error && <p role="alert">{answer.error}</p>}
  </section> : answer.error ? <p role="alert">{answer.error}</p> : null;
  const choices = options.length > 0 && <fieldset className="question-options" disabled={!editable}>
    <legend>{fileAccess ? '本次读取范围' : '可选回答'}</legend>
    {options.map(option => <label className={`question-option${selected === option.option_id ? ' selected' : ''}`} key={option.option_id}>
      <input type="radio" name={name} value={option.option_id} checked={selected === option.option_id}
        onChange={() => answer.edit(answer.draft?.text ?? '', option.option_id)} />
      <span><strong>{option.label}</strong>{option.description && <small>{option.description}</small>}</span>
    </label>)}
    {showEditor && !fileAccess && <label className={`question-option${!selected ? ' selected' : ''}`}>
      <input type="radio" name={name} checked={!selected} onChange={() => answer.edit(answer.draft?.text ?? '', null)} />
      <span>自行填写</span>
    </label>}
  </fieldset>;
  const answerLabel = selected ? '补充说明（可选）' : '填写回答';
  return <section className="question-card" aria-label="追问" data-question-step={round.question_step_ref}>
    <button ref={heading} className="question-card-heading" type="button" aria-expanded={open} onClick={() => setOpen(value => !value)}>
      <strong>{response ? '追问已回答' : answer.canAnswer ? '待回答的追问' : '追问记录'}</strong>
      {response && <span className="question-answer-summary">{label ?? '已填写回答'} · <time dateTime={response.answered_at}>
        {formatProjectTime(response.answered_at, { precision: 'second' })}</time></span>}
      <Icon name="expand" />
    </button>
    {open && <div className="question-card-body">
      {fileAccess || scopeConfirmation ? <p className="question-scope">{round.question}</p>
        : <MarkdownText text={round.question} showBlockCopy={false} />}
      {ended && <p className="muted">任务已结束，原问题和选项保留供查阅。</p>}
      {showEditor ? <form className="question-reply" onSubmit={event => { event.preventDefault(); void answer.submit(); }}>
        {choices}
        {!fileAccess && <label className="question-free-text">{answerLabel}
          <textarea className="field-control" aria-label={answerLabel} rows={3} maxLength={16000}
            value={answer.draft?.text ?? ''} disabled={!editable}
            onChange={event => answer.edit(event.target.value, selected)} />
        </label>}
        {answer.draft?.files.map(entry => <div className="action-row" key={entry.key}>
          <span>{entry.file.name}</span>
          <button type="button" className="control" disabled={!editable} aria-label={`移除 ${entry.file.name}`}
            onClick={() => answer.edit(answer.draft!.text, selected, answer.draft!.files.filter(item => item.key !== entry.key))}>移除</button>
        </div>)}
        <div className="question-actions">
          {!fileAccess && <label className="control">补交原件<input type="file" className="visually-hidden" aria-label="补交原件"
            multiple accept={attachmentFileAccept} disabled={!editable} onChange={event => {
              const files = Array.from(event.target.files ?? []); event.target.value = ''; if (files.length) answer.addFiles(files);
            }} /></label>}
          <button className="control control--quiet" type="button" onClick={() => { setOpen(false); heading.current?.focus(); }}>稍后回答</button>
          <button className="control control--primary" disabled={answer.busy || (!answer.pending &&
            (answer.stale || (!selected && !answer.draft?.text.trim() && !answer.draft?.files.length)))}>
            {answer.busy ? '正在核对…' : answer.pending ? '核对原补答' : '确认并继续'}</button>
        </div>
      </form> : <>
        {choices}
        {response ? <div className="question-receipt"><strong>你的回答</strong><p>{response.answer}</p></div>
          : !answer.canAnswer && answer.draft?.text && <div className="question-receipt"><strong>本页保留的回答</strong>
            <p>{answer.draft.text}</p></div>}
      </>}
      {!showEditor && answer.pending && <button className="control" disabled={answer.busy}
        onClick={() => void answer.submit()}>核对原补答</button>}
      {answer.pending && <p role="status">第 {answer.pending.interaction.round_number} 轮原补答结果尚未确认，核对完成前不会再次发送。</p>}
      {answer.pending && <button className="control" disabled={answer.busy} onClick={answer.endReconciliation}>
        {ended ? '结束核对' : '结束核对并重新填写'}</button>}
      {answer.stale && !answer.pending && <p role="status">{ended ? '问题已结束，本页保留的回答不会发送。'
        : '问题状态已变化，草稿未发送；请核对问题并重新选择或编辑回答。'}</p>}
      {answer.error && <p role="alert">{answer.error}</p>}
    </div>}
  </section>;
}
