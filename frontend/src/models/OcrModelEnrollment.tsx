/** 将已部署的识别模型加入实例 OCR 策略，保留默认模型和总开关。 */
import { useEffect, useRef, useState, type FormEvent } from 'react';
import { HelpPopover } from '../shared/HelpPopover';
import { BusinessWorkbenchApiClient, BusinessWorkbenchApiError, requestFailureMessage, type ChatModelDirectory, type OcrPluginConfiguration } from '../api/client';
import { recognitionLabels } from '../ocr/recognition';
import { Icon } from '../shared/Icon';

type Policy = { revision: number; configuration: OcrPluginConfiguration };

export function OcrModelEnrollment({ client, directory, openPolicy, onRegistered }: {
  client: BusinessWorkbenchApiClient; directory: ChatModelDirectory; openPolicy: () => void;
  onRegistered: (message: string) => void;
}) {
  const [policy, setPolicy] = useState<Policy>();
  const [draft, setDraft] = useState<{ ref: string; tokens: string }>();
  const [refresh, setRefresh] = useState(0);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const active = useRef<AbortController | null>(null);
  useEffect(() => {
    const controller = new AbortController();
    active.current = controller;
    setError(''); setPolicy(undefined);
    void client.ocrModelPolicy(controller.signal).then(result => {
      if (controller.signal.aborted) return;
      if (result.configuration.kind !== 'ocr') throw new Error('工作台返回了其他类型的策略。');
      setPolicy({ revision: result.revision, configuration: result.configuration });
    }).catch(cause => {
      if (!controller.signal.aborted) setError(cause instanceof BusinessWorkbenchApiError
        ? requestFailureMessage(cause, '无法读取识别策略。') : '无法读取识别策略，请检查连接后重试。');
    });
    return () => controller.abort();
  }, [client, refresh]);

  const deployed = directory.deployment?.services.flatMap(service => service.bindings.flatMap(use =>
    use.purpose === 'ocr' && use.policy_ref && use.recognition_capabilities
      && (use.adapter === 'vision_chat' || use.adapter === 'unlimited')
      ? [{ ...use, ref: use.policy_ref, service: service.service_ref }] : [])) ?? [];
  const policyRefs = new Set(policy?.configuration.models.map(model => model.model_ref));
  const enrolled = deployed.filter(model => policyRefs.has(model.ref));
  const available = deployed.filter(model => !policyRefs.has(model.ref));
  const chosen = draft ? available.find(model => model.ref === draft.ref) : available[0];
  const tokens = draft?.tokens ?? '';
  async function enroll(event: FormEvent) {
    event.preventDefault();
    const signal = active.current?.signal;
    if (!policy || !chosen || busy || !signal || signal.aborted) return;
    if (chosen.adapter !== 'unlimited' && chosen.adapter !== 'vision_chat') return;
    setDraft({ ref: chosen.ref, tokens });
    setBusy(true); setError('');
    try {
      const parameters: OcrPluginConfiguration['models'][number]['parameters'] = chosen.adapter === 'unlimited'
        ? { adapter: 'unlimited' } : { adapter: chosen.adapter, ...(tokens !== '' && { max_output_tokens: Number(tokens) }) };
      const result = await client.updateOcrModelPolicy({ default_model: policy.configuration.default_model,
        models: [...policy.configuration.models, { model_ref: chosen.ref, parameters }] }, policy.revision);
      if (signal.aborted) return;
      onRegistered(`已将 ${chosen.model_id} 纳入策略，修订 ${result.revision}。` +
        (result.application_status === 'unavailable' ? '策略已保存，可在插件管理中重新应用。' : ''));
    } catch (cause) {
      if (signal.aborted) return;
      if (!(cause instanceof BusinessWorkbenchApiError) || [401, 403, 409].includes(cause.status) || cause.status >= 500) {
        setPolicy(undefined);
      }
      setError(requestFailureMessage(cause, '未收到保存结果，请重新读取识别策略，核对模型是否已加入。'));
    } finally { if (!signal.aborted) setBusy(false); }
  }

  return <section className="registration-panel" aria-label="图像识别模型">
    <header className="help-label"><h2>加入识别策略</h2>
      <HelpPopover label="加入识别策略说明">
        <p>用于识别文档与图片。可选本实例的视觉模型或专用 OCR 服务。加入后用户可选择新模型，当前默认模型保持不变。</p>
      </HelpPopover>
    </header>
    {policy && available.length > 0 && <form onSubmit={event => void enroll(event)}>
      <label className="field">已部署的识别模型<select className="field-control" disabled={busy}
        value={chosen?.ref ?? ''} onChange={event => { setDraft({ ref: event.target.value, tokens: '' }); setError(''); }}>
        {!chosen && <option value="" disabled>重新选择识别模型</option>}
        {available.map(model => <option key={model.binding_ref} value={model.ref}>{model.model_id}</option>)}
      </select></label>
      {!chosen && <p role="status">原模型已不在待注册清单中，请选择此次要加入的模型。</p>}
      {chosen && <div className="registration-facts"><span>推理服务<strong>{chosen.service}</strong></span>
        <span>识别方式<strong>{chosen.adapter === 'unlimited' ? '专用 OCR' : '视觉语言模型'}</strong></span>
        <span>可用能力<strong>{recognitionLabels(chosen.recognition_capabilities)}</strong></span></div>}
      {chosen && chosen.adapter === 'vision_chat' && <label className="field">输出预算（Token，可选）<input placeholder="使用识别适配器默认值"
        className="field-control" type="number" min="1" max="32768" value={tokens}
        onChange={event => setDraft({ ref: chosen.ref, tokens: event.target.value })} /></label>}
      <footer>
        <button className="control control--primary" disabled={busy || !chosen} type="submit"><Icon name="add" />加入识别策略</button></footer>
    </form>}
    {!policy && !error && <p role="status">正在读取识别策略…</p>}
    {policy && available.length === 0 && <p className="registration-empty">{directory.deployment
      ? deployed.length ? '已部署的识别模型均已纳入策略。' : '本实例尚未部署 OCR 模型。'
      : '部署目录暂不可读，请从模型目录刷新或查看已保存的识别策略。'}</p>}
    {error && <p role="alert" className="error-banner">{error}</p>}
    {error && !policy && <button className="control" type="button" onClick={() => setRefresh(v => v + 1)}>重新读取策略</button>}
    {policy && <div className="registration-existing">
      {enrolled.length > 0 && <div><h3>已纳入策略</h3>
        <ul>{enrolled.map(model => <li key={model.binding_ref}>{model.model_id}</li>)}</ul></div>}
      <button type="button" className="control" onClick={openPolicy}>配置识别参数<Icon name="arrow" /></button>
    </div>}
  </section>;
}
