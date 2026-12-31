/** 仅为遇到缺证的最终步骤汇编当前可读成果。预览不产生任务、交接输入或文件。 */
import { useEffect, useState } from 'react';
import type { BusinessWorkbenchApiClient, CollaborationNode, CollaborationView } from '../api/client';

type Props = { group: CollaborationView; client: BusinessWorkbenchApiClient };
type Entry = { node: CollaborationNode; text: string[]; limits: string[] };

function needsEvidence(node: CollaborationNode) {
  return node.state === 'failed' && node.reason === 'evidence_incomplete';
}

function dependencyChains(group: CollaborationView) {
  const steps = group.plan.steps;
  const inputs = new Set(steps.flatMap(step => step.needs ?? []));
  return steps.filter(step => !inputs.has(step.key)).flatMap(step => {
    const keys = new Set([step.key]);
    for (const key of keys) {
      steps.find(item => item.key === key)?.needs?.forEach(input => keys.add(input));
    }
    const nodes = group.nodes.filter(node => keys.has(node.key));
    if (!nodes.some(needsEvidence) || nodes.some(node => !needsEvidence(node) &&
      node.state !== 'completed' && node.state !== 'blocked' && node.state !== 'skipped')) return [];
    return [{ step, nodes: nodes.filter(node => node.state === 'completed' || needsEvidence(node)) }];
  });
}

async function readEntry(client: BusinessWorkbenchApiClient, node: CollaborationNode, signal: AbortSignal): Promise<Entry> {
  if (!node.task_ref || !node.round_number || !node.task_revision) throw new Error('缺少有效版本');
  const round = await client.taskRound(node.task_ref, node.round_number, signal);
  const { result } = round;
  if (!round.is_current || round.revision !== node.task_revision || round.round_number !== node.round_number ||
      round.task_ref !== node.task_ref || result.task_ref !== node.task_ref || round.state !== node.state ||
      result.state !== node.state || round.question || !result.outputs.length ||
      (needsEvidence(node) && (round.reason_code !== node.reason || Object.keys(result.available_formats ?? {}).length))) {
    throw new Error('任务状态已变化');
  }
  const text = result.outputs.map(output => output.kind === 'document_reference' ? output.title : output.markdown);
  return { node, text, limits: result.limitations ?? [] };
}

export function RestrictedPreview({ group, client }: Props) {
  const generation = client.sessionGeneration;
  const [preview, setPreview] = useState<{ revision: number; entries: Map<string, Entry> }>();
  const chains = dependencyChains(group);
  useEffect(() => {
    const nodes = new Set(dependencyChains(group).flatMap(chain => chain.nodes));
    if (!nodes.size) return;
    // 读图轮询带来新的组对象，即使修订未变，也用原任务接口重新核权。
    const requests = new AbortController();
    const active = () => !requests.signal.aborted && generation === client.sessionGeneration && !document.hidden;
    function hide() {
      if (document.hidden) {
        requests.abort();
        setPreview(undefined);
      }
    }
    document.addEventListener('visibilitychange', hide);
    if (active()) void Promise.allSettled([...nodes].map(node => readEntry(client, node, requests.signal)))
      .then(results => {
        if (requests.signal.aborted) return;
        if (!active()) { setPreview(undefined); return; }
        const entries = new Map<string, Entry>();
        for (const result of results) {
          if (result.status === 'fulfilled') entries.set(result.value.node.key, result.value);
        }
        setPreview({ revision: group.revision, entries });
      });
    return () => { requests.abort(); document.removeEventListener('visibilitychange', hide); };
  }, [client, generation, group]);

  if (!chains.length || preview?.revision !== group.revision) return null;
  const entries = preview.entries;
  return chains.map(({ step, nodes }) => nodes.some(node => !entries.has(node.key))
    ? <p role="status" key={step.key} className="coop-alert">暂时无法核对「{step.goal}」的来源或结果版本，已收起该预览。请检查权限或刷新进度。</p>
    : <section className="coop-preview" key={step.key} aria-label="受限草稿">
    <strong>受限草稿 · {step.goal}</strong>
    <p>仅供预览，不能下载或用于后续步骤。请补齐资料后重新执行，或确认缩小范围后重新核验。</p>
    {nodes.map(node => {
      const entry = entries.get(node.key)!;
      const position = group.plan.steps.findIndex(item => item.key === node.key);
      return <div key={node.key}>
        <strong>{needsEvidence(node) ? '待核实' : '已完成'} · 步骤 {position + 1} · {group.plan.steps[position].goal}</strong>
        <small>{node.agent.name} · 第 {node.round_number} 轮 · 修订 {node.task_revision}</small>
        {entry.text.map((text, index) => <p key={index}>{text}</p>)}
        {entry.limits.map((limit, index) => <small key={index}>{limit}</small>)}
      </div>;
    })}
  </section>);
}
