/** 在模型目录注册对话与 OCR 模型，打开参数配置或切换新任务默认模型。 */
import { useCallback, useEffect, useRef, useState } from 'react';
import { BusinessWorkbenchApiClient, BusinessWorkbenchApiError, requestFailureMessage, type ChatModelDirectory } from '../api/client';
import { Icon } from '../shared/Icon';
import { PageLayout } from '../shared/PageLayout';
import { formatProjectTime } from '../shared/projectTime';
import { workspaceTitles, type NavigationGuard } from '../shared/workspaces';
import { ModelRegistrationForm } from './ModelRegistrationForm';
import { OcrModelEnrollment } from './OcrModelEnrollment';
import { ModelConfigurationPage } from './ModelConfigurationPage';
import { DeploymentCatalog } from './DeploymentCatalog';
import { PluginConfigurationEditor } from '../plugins/PluginConfigurationEditor';
import './ModelConfigurationPage.css';

const deploymentIssues: Partial<Record<NonNullable<ChatModelDirectory['deployment_status']>, string>> = {
  unavailable: '部署目录暂不可用。',
  unprepared: '部署目录缺少发布证明，暂时无法展示绑定。',
  stale: '部署目录与当前发布不一致，暂时无法展示绑定。',
};

type TextCheck = NonNullable<ChatModelDirectory['models'][number]['last_text_check']>;
const checkLabels: Record<TextCheck['result'], string> = {
  verified: '收到完整文本回复',
  authorization_failed: '授权失败，请核对服务凭据和权限',
  connection_failed: '无法连接，请核对地址和网络',
  capacity_unavailable: '容量不足，请核对服务窗口和并发占用',
  timeout: '检查超时，请核对负载和启动时间',
  protocol_invalid: '协议不匹配，请核对接口、分词和流式响应',
  inference_failed: '模型服务执行失败，请查看上游日志',
  empty_response: '没有收到正文',
  stream_incomplete: '回复中断，缺少结束信号',
};

type Props = {
  client: BusinessWorkbenchApiClient;
  modelRef?: string;
  modelPurpose?: 'ocr';
  openModel: (ref?: string) => void;
  openOcrPolicy: () => void;
  onSaved: () => void;
  registerNavigationGuard: (guard: NavigationGuard | null) => void;
};

export function ChatModelsPage({ client, modelRef, modelPurpose, openModel, openOcrPolicy, onSaved, registerNavigationGuard }: Props) {
  const [directory, setDirectory] = useState<ChatModelDirectory | null>(null);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [accessDenied, setAccessDenied] = useState(false);
  const [busy, setBusy] = useState(false);
  const [checking, setChecking] = useState('');
  const [refresh, setRefresh] = useState(0);
  const [registering, setRegistering] = useState<'chat' | 'ocr' | null>(null);
  const modelRegistered = useCallback((message = '模型已注册，可在目录中核对已启用的能力。') => {
    setNotice(message);
    setRegistering(null); setRefresh(value => value + 1); onSaved();
  }, [onSaved]);
  const directoryRequest = useRef<AbortController | null>(null);
  const heading = useRef<HTMLHeadingElement | null>(null);
  const registrationOpen = registering !== null && directory !== null && !accessDenied;
  const view = modelRef || modelPurpose ? 'configuration' : registrationOpen ? 'registration' : 'directory';
  const directoryBack = { label: workspaceTitles.models, onClick: () => openModel() };
  const previousView = useRef(view);
  useEffect(() => {
    if (view !== previousView.current && view !== 'configuration') heading.current?.focus();
    previousView.current = view;
  }, [view]);
  useEffect(() => {
    setDirectory(null); setError(''); setAccessDenied(false); setChecking('');
    if (modelPurpose === 'ocr') return;
    const controller = new AbortController();
    directoryRequest.current = controller;
    void client.chatModels(controller.signal).then(value => {
      if (!controller.signal.aborted) setDirectory(value);
    }).catch(reason => { if (!controller.signal.aborted) {
      setError(requestFailureMessage(reason, '无法读取模型目录，请检查连接后重试。'));
      setAccessDenied(reason instanceof BusinessWorkbenchApiError && [401, 403].includes(reason.status));
    } });
    return () => controller.abort();
  }, [client, refresh, modelPurpose]);
  async function checkText(ref: string) {
    const signal = directoryRequest.current?.signal;
    if (!signal || signal.aborted || checking || busy) return;
    setChecking(ref); setError(''); setNotice('');
    try {
      const receipt = await client.checkChatModel(ref, signal);
      if (!signal.aborted) setDirectory(current => current && {
        ...current,
        models: current.models.map(item => item.model_ref === ref ? { ...item, last_text_check: receipt } : item),
      });
    } catch (reason) {
      if (signal.aborted) return;
      setError(requestFailureMessage(reason, '未收到检查回执，请刷新目录核对结果。'));
      if (reason instanceof BusinessWorkbenchApiError && [401, 403].includes(reason.status)) setAccessDenied(true);
    } finally {
      if (!signal.aborted) setChecking('');
    }
  }
  async function activate(ref: string) {
    if (!directory?.active_model_ref || busy) return;
    const controller = directoryRequest.current;
    if (!controller || controller.signal.aborted) return;
    setBusy(true); setError(''); setNotice('');
    try {
      const committed = await client.activateChatModel(ref, directory.active_model_ref);
      if (controller.signal.aborted) return;
      setDirectory(committed); setNotice('默认模型选择已提交。');
      onSaved();
      try {
        const updated = await client.chatModels(controller.signal);
        if (!controller.signal.aborted) setDirectory(updated);
      } catch (reason) {
        if (controller.signal.aborted) return;
        setNotice('默认模型选择已提交，目录待刷新。无需再次提交。');
        if (reason instanceof BusinessWorkbenchApiError && [401, 403].includes(reason.status)) {
          setDirectory(null); setAccessDenied(true); setError(reason.message);
        }
      }
    } catch (reason) {
      if (controller.signal.aborted) return;
      if (reason instanceof BusinessWorkbenchApiError && [401, 403].includes(reason.status)) { setDirectory(null); setAccessDenied(true); }
      setError(requestFailureMessage(reason, '暂时无法确认默认模型，请刷新目录核对。'));
    } finally { setBusy(false); }
  }
  if (modelPurpose === 'ocr') return <PageLayout title="图像识别策略" className="model-configuration"
    back={directoryBack}>
    {!accessDenied && <PluginConfigurationEditor client={client} pluginId="ocr" title="图像识别" registerNavigationGuard={registerNavigationGuard}
      onClose={directoryBack.onClick} onSaved={onSaved}
      onPermissionDenied={message => { setAccessDenied(true); setError(message); }} />}
    {accessDenied && <p className="error-banner" role="alert">{error}</p>}
  </PageLayout>;
  if (modelRef) {
    if (!directory) return <PageLayout title="模型参数" back={directoryBack}>
      {error ? <p className="error-banner" role="alert">{error}</p> : <p className="empty-state" role="status">正在读取模型。</p>}
      {error && !accessDenied && <button className="control" onClick={() => setRefresh(value => value + 1)}>重新读取模型</button>}
    </PageLayout>;

    const selected = directory.models.find(model => model.model_ref === modelRef);
    if (selected?.managed) return <ModelConfigurationPage key={modelRef} model={selected} client={client} onBack={directoryBack.onClick}
      onSaved={onSaved} registerNavigationGuard={registerNavigationGuard} />;
    return <PageLayout title={selected?.name ?? '模型未登记'} back={directoryBack}>
      {selected ? <section className="model-static"><h2>部署静态参数</h2>
        <dl>
          <div><dt>提供方</dt><dd>{selected.provider_ref}</dd></div>
          <div><dt>单次调用预算</dt><dd className={selected.static_timeout_seconds == null ? 'muted' : undefined}>{selected.static_timeout_seconds == null ? '未提供' : `${selected.static_timeout_seconds} 秒`}</dd></div>
          <div><dt>采样温度</dt><dd className={selected.static_temperature == null ? 'muted' : undefined}>{selected.static_temperature ?? '未提供'}</dd></div>
          <div><dt>工具调用</dt><dd>{selected.capabilities?.tools ? '已声明' : '未启用'}</dd></div>
          <div><dt>结构化输出</dt><dd>{selected.capabilities?.structured_output ? '已声明' : '未启用'}</dd></div>
        </dl>
      </section>
        : <p className="empty-state">此模型已移除或链接无效。</p>}
    </PageLayout>;
  }
  if (registrationOpen) return <PageLayout title="注册模型" className="registration-page" headingRef={heading}
    back={{ label: workspaceTitles.models, onClick: () => setRegistering(null) }}>
    <div className="registration-layout">
      <nav className="registration-uses" aria-label="模型用途">
        <h2>模型用途</h2>
        <button type="button" aria-pressed={registering === 'chat'} onClick={() => setRegistering('chat')}>
          对话生成
        </button>
        <button type="button" aria-pressed={registering === 'ocr'} onClick={() => setRegistering('ocr')}>
          图像识别
        </button>
      </nav>
      {registering === 'chat' ? <ModelRegistrationForm client={client} directory={directory} onRegistered={modelRegistered} />
        : <OcrModelEnrollment client={client} directory={directory} onRegistered={modelRegistered} openPolicy={() => {
            setRegistering(null); openOcrPolicy();
          }} />}
    </div>
  </PageLayout>;
  const status = directory?.deployment_status;
  const issue = status && deploymentIssues[status];
  return <PageLayout title="模型配置" className="chat-model-directory" headingRef={heading}
    actions={<div className="toolbar"><button className="control" disabled={busy} onClick={() => setRefresh(value => value + 1)}>刷新列表</button>
      {directory && !accessDenied && status !== 'not_deployed' && <button className={issue ? 'control' : 'control control--primary'}
        onClick={() => { setNotice(''); setRegistering('chat'); }}><Icon name="add" />注册模型</button>}</div>}>
    {error && <p className="error-banner" role="alert">{error}</p>}
    {notice && <p className="notice" role="status">{notice}</p>}
    {!directory && !error && <p className="empty-state" role="status">正在读取模型列表。</p>}
    {directory?.models.length && !directory.active_model_ref ? <p className="notice">模型已登记，正在等待服务端完成首次准备。</p> : null}
    {directory?.active_model_ref && !directory.models.some(model => model.model_ref === directory.active_model_ref) &&
      <p className="notice">当前默认模型已移除，请重新选择新任务默认模型。</p>}
    {status === 'not_deployed' && Boolean(directory?.models.length) && <p className="notice">当前没有可读取的部署目录，可继续查看已保存的模型策略。</p>}
    {issue && <div className="model-deployment-issue">
      <p role="status"><strong>{issue}</strong> 可继续查看已保存的策略。</p>
      <details><summary>如何恢复部署目录</summary>
        <ul><li>OCI 部署可使用 <code>config restore-projections</code> 从活动代恢复。</li>
          <li>原生工作台可从已批准的冻结代重新安装。</li></ul>
      </details>
    </div>}
    {!accessDenied && directory && !directory.models.length && <section className="model-empty">
      <h2>尚未登记对话模型</h2>
      {status === 'not_deployed' && <>
        <p>此站点尚未开放网页注册。使用 Docker 单机版时，请部署管理员确认没有在途任务，保持数据库运行，在安装目录依次执行</p>
        <ol>
          <li><code>docker compose stop web</code></li>
          <li><code>docker compose run --rm --no-deps setup model</code>，按提示授权一个 HTTPS 文本服务。</li>
          <li><code>docker compose up -d --wait</code>，启动时会发送一次测试请求。</li>
          <li><code>docker compose run --rm --no-deps setup status</code>，查看验证结果。</li>
        </ol>
        <p>验证失败时请重复以上步骤，在第二步的命令末尾加 <code>--replace-pending</code> 修正未生效的配置。</p>
        <p>原生单机包请在服务器停止实例后执行 <code>./lyfk instance model</code>。受管站点请先配置推理服务。</p>
      </>}
      {!issue && status !== 'not_deployed' && <p>在“注册模型”中查看可用的推理服务。</p>}
    </section>}
    {!accessDenied && Boolean(directory?.models.length) && <ul className="chat-model-grid" aria-label="对话模型">
      {directory?.models.map(model => {
        const active = model.model_ref === directory.active_model_ref;
        const missingTools = !model.capabilities?.tools;
        const lastCheck = model.last_text_check;
        return <li className={'chat-model-card' + (active ? ' is-active' : '')} key={model.model_ref}>
          <div className="chat-model-status">
            <h2>{model.name}</h2>
            {active && <span className="chat-model-default"><Icon name="check" />新任务使用中</span>}
          </div>
          <p className="chat-model-provider">{model.provider_ref}</p>
          <dl><div><dt>参数管理</dt><dd>{model.managed ? '按档位配置' : '部署静态配置'}</dd></div>
            {model.context_length != null && <div><dt>上下文窗口</dt><dd>{model.context_length.toLocaleString('zh-CN')} Token</dd></div>}
            <div><dt>工具调用</dt><dd>{missingTools ? '未启用' : '已声明'}</dd></div>
            <div><dt>结构化输出</dt><dd>{model.capabilities?.structured_output ? '已声明' : '未启用'}</dd></div>
          </dl>
          {missingTools && <p className="notice">仅支持文本对话。使用附件、知识库或外部服务需要工具调用能力。</p>}
          <details className="text-model-check">
            <summary>文本检查 · <span role="status">{checking === model.model_ref ? '检查中…'
              : lastCheck ? checkLabels[lastCheck.result] : '尚未检查'}</span></summary>
            {lastCheck && <time dateTime={lastCheck.checked_at}>{formatProjectTime(lastCheck.checked_at)}</time>}
            <p>仅发送一条固定短句，可能产生推理费用。结果保留到工作台服务重启。</p>
            <button type="button" className="control" disabled={busy || Boolean(checking)}
              onClick={() => void checkText(model.model_ref)}>检查文本生成</button>
          </details>
          <div className="chat-model-actions"><button className="control" type="button"
            onClick={() => openModel(model.model_ref)}>{model.managed ? '配置参数' : '查看模型'}<Icon name="arrow" /></button>
            {!active && <button className="control" type="button" disabled={busy || Boolean(checking) || !directory.active_model_ref}
              onClick={() => void activate(model.model_ref)}>设为新任务默认</button>}</div>
        </li>;
      })}
    </ul>}
    {!accessDenied && <section className="chat-model-policy">
      <div><h2>OCR 模型策略</h2><p>默认模型、调用预算与识别参数</p></div>
      <button className="control" type="button" onClick={openOcrPolicy}>配置图像识别策略<Icon name="arrow" /></button>
    </section>}
    {directory?.deployment && <details className="model-deployment-details">
      <summary className="catalog-disclosure">
        <span>部署绑定与协议检查</span>
        <span className="catalog-disclosure-count">{directory.deployment.services.length} 个服务</span>
        <Icon name="expand" /></summary>
      {directory.deployment_checks_status === 'unavailable' && <p className="notice">协议回执不完整或暂不可读，请按绑定核对检查结果。</p>}
      {directory.deployment_checks_status === 'stale' && <p className="notice">协议回执属于其他配置，当前绑定尚待重新核验。</p>}
      <DeploymentCatalog catalog={directory.deployment} openModel={openModel} />
    </details>}
  </PageLayout>;
}
