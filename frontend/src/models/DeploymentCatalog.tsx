/** 按用途或服务浏览模型绑定，协议结果就地展示，运行参数按需展开。 */
import { useState } from 'react';
import type { ChatModelDirectory } from '../api/client';
import { Icon } from '../shared/Icon';
import { formatProjectTime } from '../shared/projectTime';

type Catalog = NonNullable<ChatModelDirectory['deployment']>;
type Service = Catalog['services'][number];
type Use = Service['bindings'][number];
type Grouping = 'purpose' | 'service';
type Binding = { use: Use; service: Service };
type Group = { id: string; label: string; bindings: Binding[]; service?: Service };
const purposes = { chat: '主对话与评测', ocr: '图像识别', knowledge_embedding: '知识嵌入' };
const checks = { verified: '协议验证通过', unauthorized: '服务拒绝授权', failed: '协议验证失败' };

function policyStatus(use: Use) {
  if (use.purpose === 'ocr') {
    if (use.policy_revision == null) return '策略未准备';
    if (use.policy_enabled == null) return '未纳入当前策略';
    return use.policy_enabled ? '策略启用' : '策略停用';
  }
  if (use.policy_enabled == null) return null;
  if (use.purpose === 'chat') return use.policy_enabled ? '新任务默认' : '可选模型';
  return use.policy_enabled ? '策略启用' : '策略停用';
}

function ServiceFacts({ service }: { service: Service }) {
  return <>
    <div><dt>所在节点</dt><dd>{service.node}</dd></div>
    <div><dt>服务归属</dt><dd>{service.owner === 'external' ? '外部服务' : '实例管理'}</dd></div>
    <div><dt>容量组</dt><dd>{service.capacity_ref}</dd></div>
    <div><dt>限流方式</dt><dd>{service.admission === 'runtime' ? `并发 ${service.slots}` : '提供方限流'}</dd></div>
  </>;
}

function BindingRow({ binding, grouping, openModel }: {
  binding: Binding; grouping: Grouping; openModel: (ref: string) => void;
}) {
  const { use, service } = binding;
  const policy = policyStatus(use), check = use.latest_check;
  return <li className="catalog-binding">
    <details>
      <summary className="catalog-binding-summary">
        <span className="catalog-model">
          <strong>{use.model_id}</strong>
          <span className="catalog-model-caption"><span>{grouping === 'purpose' ? service.service_ref : purposes[use.purpose]}</span>
            {policy && <span>{policy}</span>}</span>
        </span>
        <span className="catalog-check" data-result={check?.result ?? 'pending'}>
          {check ? checks[check.result] : '待协议回执'}
        </span>
        <span className="catalog-chevron"><Icon name="expand" /></span>
      </summary>
      <div className="catalog-binding-detail">
        <dl className="catalog-facts">
          <div><dt>适配器</dt><dd>{use.adapter}</dd></div>
          <div><dt>凭据引用</dt><dd>{use.credential_reference_assigned ? '已分配' : '未分配'}</dd></div>
          {use.policy_revision != null && <div><dt>策略修订</dt><dd>{use.policy_revision}</dd></div>}
          <div><dt>最近协议检查</dt><dd>{check
            ? <time dateTime={check.checked_at}>{formatProjectTime(check.checked_at)}</time> : '当前配置尚无协议回执'}</dd></div>
          {grouping === 'purpose' && <ServiceFacts service={service} />}
        </dl>
        {use.purpose === 'chat' && use.policy_ref && <button type="button" className="catalog-action"
          onClick={() => openModel(use.policy_ref!)}>查看对话模型<Icon name="arrow" /></button>}
      </div>
    </details>
  </li>;
}

export function DeploymentCatalog({ catalog, openModel }: {
  catalog: Catalog; openModel: (ref: string) => void;
}) {
  const [grouping, setGrouping] = useState<Grouping>('purpose');
  const [selection, setSelection] = useState({ purpose: '', service: '' });
  const byService = catalog.services.map(service => ({ id: service.service_ref, label: service.service_ref,
    service, bindings: service.bindings.map(use => ({ use, service })) }));
  const bindings = byService.flatMap(group => group.bindings);
  const groups: Group[] = grouping === 'service' ? byService : Object.entries(purposes)
    .map(([id, label]) => ({ id, label, bindings: bindings.filter(({ use }) => use.purpose === id) }))
    .filter(group => group.bindings.length);
  const selected = groups.find(group => group.id === selection[grouping]) ?? groups[0];

  return <section className="deployment-catalog" aria-label="部署模型目录">
    <div className="catalog-index">
      <div className="catalog-switch" role="group" aria-label="目录分组">
        <button type="button" aria-pressed={grouping === 'purpose'} onClick={() => setGrouping('purpose')}>按用途</button>
        <button type="button" aria-pressed={grouping === 'service'} onClick={() => setGrouping('service')}>按服务</button>
      </div>
      {groups.length > 0 && <div className="catalog-selection" role="group" aria-label={grouping === 'purpose' ? '选择用途' : '选择服务'}>
        {groups.map(group => <button type="button" key={group.id} aria-pressed={group.id === selected?.id}
          onClick={() => setSelection(current => ({ ...current, [grouping]: group.id }))}>
          <span>{group.label}</span>
          {group.bindings.some(({ use }) => use.latest_check && use.latest_check.result !== 'verified')
            && <span className="catalog-alert" aria-label="有协议检查异常"><Icon name="info" /></span>}
          {group.bindings.length > 0 && <span className="catalog-count" aria-label={`${group.bindings.length} 项绑定`}>{group.bindings.length}</span>}
        </button>)}
      </div>}
    </div>
    {selected ? <section className="catalog-panel" key={grouping + selected.id} aria-label={selected.label}>
      {selected.bindings.length ? <ul className="catalog-bindings">
        {selected.bindings.map(binding => <BindingRow key={binding.use.binding_ref} binding={binding} grouping={grouping} openModel={openModel} />)}
      </ul> : <p className="catalog-empty">此服务尚未绑定模型用途。</p>}
      {selected.service && <details className="catalog-service-detail"><summary>服务详情<Icon name="expand" /></summary>
        <dl className="catalog-facts"><ServiceFacts service={selected.service} /></dl></details>}
    </section> : <p className="catalog-empty">{catalog.services.length ? '当前没有已绑定的模型用途。' : '当前没有登记的推理服务。'}</p>}
  </section>;
}
