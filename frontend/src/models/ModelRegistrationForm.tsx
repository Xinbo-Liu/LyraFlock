/** 从推理服务发现并注册对话模型，发布期间按回执重连工作台。 */
import { useEffect, useRef, useState } from 'react';
import { HelpPopover } from '../shared/HelpPopover';
import { BusinessWorkbenchApiClient, BusinessWorkbenchApiError, requestFailureMessage, type ChatModelDirectory } from '../api/client';
import { Icon } from '../shared/Icon';

type Services = Awaited<ReturnType<BusinessWorkbenchApiClient['modelRegistrationServices']>>;
type Candidates = Awaited<ReturnType<BusinessWorkbenchApiClient['modelRegistrationCandidates']>>;
type Receipt = Awaited<ReturnType<BusinessWorkbenchApiClient['registerChatModel']>>;
type Registration = Parameters<BusinessWorkbenchApiClient['registerChatModel']>[0];
const pendingKey = 'workbench.pending-model-registration';

function lastOperation() {
  try { return sessionStorage.getItem(pendingKey); }
  catch { return null; }
}

function rememberOperation(operation: string | null) {
  try {
    if (operation) sessionStorage.setItem(pendingKey, operation);
    else sessionStorage.removeItem(pendingKey);
  } catch { /* 浏览器禁用存储时，当前页面仍可用内存中的编号跟踪注册。 */ }
}

export function ModelRegistrationForm({ client, directory, onRegistered }: {
  client: BusinessWorkbenchApiClient; directory: ChatModelDirectory; onRegistered: () => void;
}) {
  const [catalog, setCatalog] = useState<Services>();
  const [{ service, model }, setSelection] = useState({ service: '', model: '' });
  const [serviceError, setServiceError] = useState('');
  // 请求失败时仍可手工输入模型名；尚未返回的请求显示读取进度。
  const [candidates, setCandidates] = useState<Candidates | null>();
  const [operation, setOperation] = useState(lastOperation);
  const [receipt, setReceipt] = useState<Receipt>();
  const [error, setError] = useState('');
  const [sending, setSending] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const submission = useRef<AbortController | null>(null);
  useEffect(() => () => submission.current?.abort(), [client]);

  useEffect(() => {
    const controller = new AbortController();
    setServiceError('');
    void client.modelRegistrationServices(controller.signal).then(result => {
      if (controller.signal.aborted) return;
      setCatalog(result);
      setSelection(prior => result.services?.includes(prior.service) ? prior : { service: result.services?.[0] ?? '', model: '' });
    }).catch(cause => { if (!controller.signal.aborted) {
      setCatalog(undefined);
      setServiceError(requestFailureMessage(cause, '无法读取推理服务，请检查连接后重试。'));
    } });
    return () => controller.abort();
  }, [client, refresh]);

  const generation = catalog?.generation;
  useEffect(() => {
    if (!generation || !service) return;
    const controller = new AbortController();
    setCandidates(undefined);
    void client.modelRegistrationCandidates(service, generation, controller.signal).then(result => {
      if (!controller.signal.aborted) setCandidates(result);
    }).catch(cause => {
      if (controller.signal.aborted) return;
      if (cause instanceof BusinessWorkbenchApiError && [401, 403, 409].includes(cause.status)) {
        setCatalog(undefined);
        setServiceError(cause.status === 409 ? '活动配置已变化，请重新读取推理服务。' : cause.message);
      } else setCandidates(null);
    });
    return () => controller.abort();
  }, [client, service, generation]);

  useEffect(() => {
    if (!operation) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    let delay = 1000;
    async function read() {
      try {
        const result = await client.modelRegistrationStatus(operation!, controller.signal);
        if (controller.signal.aborted) return;
        setReceipt(result); setError('');
        if (result.state !== 'pending') {
          if (!result.retry_request) rememberOperation(null);
          setOperation(null);
          if (result.state === 'registered') onRegistered();
          return;
        }
      } catch (cause) {
        if (controller.signal.aborted) return;
        if (cause instanceof BusinessWorkbenchApiError && [401, 403].includes(cause.status)) {
          rememberOperation(null); setOperation(null); setCatalog(undefined); setReceipt(undefined);
          setError(''); setServiceError(cause.message); return;
        }
        setError('正在等待工作台返回注册结果。');
      }
      delay = Math.min(5000, delay * 2);
      timer = setTimeout(() => void read(), delay);
    }
    void read();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [client, operation, onRegistered]);

  async function submit(request: Registration) {
    if (submission.current || operation) return;
    const controller = new AbortController();
    submission.current = controller;
    const { signal } = controller;
    setSending(true);
    if (!receipt?.retry_request) setReceipt(undefined);
    setError('');
    try {
      const result = await client.registerChatModel(request, signal);
      if (signal.aborted) return;
      setReceipt(result);
      if (result.state === 'pending') {
        rememberOperation(result.operation); setOperation(result.operation);
      } else {
        if (!result.retry_request) rememberOperation(null);
        if (result.state === 'registered') onRegistered();
      }
    } catch (cause) {
      if (!signal.aborted) {
        if (cause instanceof BusinessWorkbenchApiError && [401, 403, 409].includes(cause.status)) {
          setCatalog(undefined); setServiceError(cause.message);
          if (cause.status !== 409 || request === receipt?.retry_request) {
            rememberOperation(null); setReceipt(undefined);
          }
        } else setError(requestFailureMessage(cause, '未收到注册结果，请检查连接后重新验证。'));
      }
    } finally {
      if (submission.current === controller) submission.current = null;
      if (!signal.aborted) setSending(false);
    }
  }

  const deployed = directory.deployment?.services.find(s => s.service_ref === service);
  const locked = sending || Boolean(operation);
  const retry = receipt?.retry_request;
  function chooseModel(value: string, targetService = service) {
    if (value === model && targetService === service) return;
    setSelection({ service: targetService, model: value });
    setError('');
    if (!retry) setReceipt(undefined);
  }
  const failed = receipt?.state === 'failed';
  const submitLabel = (failed && !retry) || error ? '重新验证并注册' : '验证并注册';
  const feedback = <>
    {receipt && <p role={failed ? 'alert' : 'status'} className={failed ? 'error-banner' : 'notice'}>{receipt.message}</p>}
    {retry && <button type="button" className="control" disabled={locked} onClick={() => void submit(retry)}>重试原申请</button>}
    {error && <p role={operation ? 'status' : 'alert'} className={operation ? 'notice' : 'error-banner'}>{error}</p>}
    {serviceError && <><p role="alert" className="error-banner">{serviceError}</p>
      <button type="button" className="control" onClick={() => setRefresh(value => value + 1)}>重新读取服务</button></>}
  </>;
  const protocol = candidates?.provider_ref === 'vllm_chat_http_v1' ? 'vLLM'
    : candidates?.provider_ref === 'ollama_native_http_v2' ? 'Ollama' : candidates?.provider_ref;
  return <section className="registration-panel" aria-label="注册对话模型">
    <header className="help-label"><h2>对话生成模型</h2>
      <HelpPopover label="注册对话模型说明">
        <p>用于聊天与任务执行。从推理服务目录选择模型，或输入完整模型名。注册会验证生成协议，当前默认模型保持不变。</p>
      </HelpPopover>
    </header>
    {catalog?.services?.length ? <form onSubmit={event => {
      event.preventDefault();
      if (catalog.generation && service && model.trim())
        void submit({ generation: catalog.generation, service_ref: service, model_id: model.trim() });
    }}>
      <label className="field">推理服务<select className="field-control" value={service} disabled={locked}
        onChange={e => { chooseModel('', e.target.value); setCandidates(undefined); }}>
        {catalog.services.map(ref => <option key={ref} value={ref}>{ref}</option>)}</select></label>
      {(deployed || protocol) && <div className="registration-facts">
        {deployed && <span>所在节点<strong>{deployed.node}</strong></span>}
        {protocol && <span>服务协议<strong>{protocol}</strong></span>}
      </div>}
      <label className="field">服务模型名<input className="field-control" value={model} required
        autoComplete="off" placeholder="输入模型名，或从下方选择" disabled={locked} onChange={e => chooseModel(e.target.value)} /></label>
      <div className="registration-discovery" aria-live="polite">
        {candidates?.models?.length ? <><span>{candidates.status === 'partial' ? `服务目录（前 ${candidates.models.length} 项）` : '服务目录'}</span>
          <ul aria-label="服务报告的模型">{candidates.models.map(name =>
            <li key={name}><button type="button" disabled={locked} aria-pressed={model === name}
              onClick={() => chooseModel(name)}><Icon name={model === name ? 'check' : 'add'} />{name}</button></li>)}</ul></>
          : candidates === null || candidates?.status === 'unavailable' ? '服务目录暂不可读，可输入模型名继续验证。'
          : candidates ? '服务目录未返回模型。' : '正在读取服务报告的模型…'}
      </div>
      {feedback}
      <footer>
        <button type="submit" className="control control--primary" disabled={!model.trim() || locked}>
          <Icon name="check" />{locked ? '注册处理中' : submitLabel}</button></footer>
    </form> : catalog ? <div className="registration-empty" role="status">
      <strong>暂无可注册的推理服务</strong>
      <p>请联系部署管理员开放服务后重试。</p>
      <button type="button" className="control" onClick={() => setRefresh(value => value + 1)}>重新读取服务</button>
    </div> :
      !serviceError && <p role="status">正在读取推理服务。</p>}
    {!catalog?.services?.length && feedback}
  </section>;
}
