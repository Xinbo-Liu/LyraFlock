/** 呈现已授权的只读业务卡片及表格；操作选项展示为标签和说明列表。 */
import type { BusinessWorkbenchApiClient, TaskResult } from '../api/client';
import { ToolResultReader } from './ToolResultReader';
import { resultCitationTarget, type NumberedCitation, type ResultCitationRequest } from '../knowledge/sourceLocation';

export function ResultCards({ cards, client, conversationId, adoptedCitations = [], citationRequest, onCitation, onCitationClose,
  onAccessInvalidated }: {
  cards: NonNullable<TaskResult['cards']>; client?: BusinessWorkbenchApiClient; conversationId?: string;
  adoptedCitations?: NumberedCitation[]; citationRequest?: ResultCitationRequest | null;
  onCitation?: (citation: NumberedCitation['citation'], entry: HTMLElement) => void; onCitationClose?: () => void;
  onAccessInvalidated?: () => void;
}) {
  const citationsFor = (resultRef: string | null | undefined) => adoptedCitations.filter(item =>
    resultCitationTarget(item.citation)?.resultRef === resultRef);
  const groups = new Map<string, typeof cards>();
  for (const card of cards) {
    if (!card.source_tool) continue;
    const entries = groups.get(card.source_tool) ?? [];
    entries.push(card); groups.set(card.source_tool, entries);
  }
  return <>{groups.size > 0 && <section className="source-results" aria-label="查询结果">
    <h3>查询结果</h3>
    {[...groups].map(([tool, entries]) => <div className="source-group" key={tool}>
      {entries.length > 1 && <h4>{entries[0].title}</h4>}
      {entries.map((card, index) => {
        const title = entries.length === 1 ? card.title : `第 ${index + 1} 次查询`;
        const count = card.source_count == null ? '来源数量待读取' : `${card.source_count} 份来源`;
        const status = card.result_status === 'empty' ? '无结果' : card.result_status === 'failed' ? '查询失败'
          : card.result_status === 'unavailable' ? '暂不可用' : card.result_status === 'degraded'
          ? ['部分返回', count].filter(Boolean).join(' · ') : count;
        const adopted = citationsFor(card.result_ref);
        if (card.result_ref && client && conversationId && (card.result_status !== 'empty' || adopted.length > 0)) {
          const sources = card.result_contract_ref === 'plugin.source_result.v1';
          return <ToolResultReader key={card.card_ref} client={client} conversationId={conversationId}
            resultRef={card.result_ref} dataPath={sources ? ['sources'] : card.result_path ?? []}
            label={title} summary={status} initialLimit={sources ? 10 : 50} adoptedCitations={adopted}
            citationRequest={citationRequest} onCitation={onCitation} onCitationClose={onCitationClose}
            onAccessInvalidated={onAccessInvalidated} />;
        }
        if (card.rows?.length || card.actions?.length) return <details key={card.card_ref}>
          <summary className="source-row"><span>{title}</span><small>{status}</small></summary><CardPreview card={card} />
        </details>;
        return <div className="source-row" key={card.card_ref}><span>{title}</span><small>{status}</small></div>;
      })}
    </div>)}
  </section>}{cards.filter(card => !card.source_tool).map(card =>
    <section className="result-card" key={card.card_ref}>
      <h3>{card.title}</h3><CardPreview card={card} />
      {card.result_ref && client && conversationId && <ToolResultReader client={client}
        conversationId={conversationId} resultRef={card.result_ref} dataPath={card.result_path ?? []}
        adoptedCitations={citationsFor(card.result_ref)} citationRequest={citationRequest}
        onCitation={onCitation} onCitationClose={onCitationClose} onAccessInvalidated={onAccessInvalidated} />}
    </section>)}</>;
}

function CardPreview({ card }: { card: NonNullable<TaskResult['cards']>[number] }) {
  const rows = card.rows ?? [];
  const columns = [...new Set(rows.flatMap(row => Object.keys(row)))];
  return <><p>{card.text}</p>{columns.length > 0 && <div className="table-wrap"><table>
        <thead><tr>{columns.map(column => <th key={column}>{column}</th>)}</tr></thead>
        <tbody>{rows.map((row, index) => <tr key={index}>{columns.map(column =>
          <td key={column}>{String(row[column] ?? '')}</td>)}</tr>)}</tbody>
      </table></div>}
      {!!card.actions?.length && <ul>{card.actions.map(action =>
        <li key={action.action_ref}>{action.label}{action.description && `：${action.description}`}</li>)}</ul>}
    </>;
}
