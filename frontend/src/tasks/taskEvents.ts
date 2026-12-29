/** 安全步骤的业务动作和回执；执行状态只描述本次尝试，不决定整轮结论。 */
import type { TaskHistoryEvents } from '../api/client';

export type TaskEvent = TaskHistoryEvents['items'][number];
export function readingRange(coverage: NonNullable<TaskEvent['reading_coverage']>[number], event: TaskEvent) {
  const extension = event.attachment_filename?.split('.').pop()?.toLowerCase();
  const units: Record<string, string> = { docx: '部件', xlsx: '工作表', pdf: '页' };
  const unit = event.activity === 'attachment.read' ? (units[extension ?? ''] ?? '页或部件') : '内容片段';
  if (!coverage.read_characters) return '本次未取得可读文字。';
  const start = `${unit} ${coverage.start_unit + 1} 的第 ${coverage.start_character + 1}`;
  const end = coverage.end_character > 0
    ? `${unit} ${coverage.end_unit + 1} 的第 ${coverage.end_character} 个字符`
    : `${unit} ${coverage.end_unit} 末尾`;
  const range = coverage.start_unit === coverage.end_unit
    ? `${start}–${coverage.end_character} 个字符`
    : `${start} 个字符至${end}`;
  return `读取范围：${range}（共 ${coverage.total_units} 个${unit}）；本次读取 ${coverage.read_characters} 字符。`;
}

const activityNames: Record<NonNullable<TaskEvent['activity']>, string> = {
  'attachment.read': '读取会话附件', 'task.prepare_answer': '核验回答依据', 'task.ask_user': '请求补充信息',
  'knowledge.search': '检索资料', 'calculator.compute': '计算', reading: '读取资料', tool: '使用工具',
  delegation: '协作处理', validation: '核验回答', request: '处理请求'
};
const kindNames: Record<TaskEvent['kind'], string> = {
  model: '模型调用', tool: '工具执行', delegation: '任务协作', validation: '结果核验'
};

export function taskEventName(event: TaskEvent) {
  return event.activity ? activityNames[event.activity] : kindNames[event.kind];
}

export function taskEventOutcome(event: TaskEvent, activeRound: boolean) {
  if (event.state === 'unknown') return '结果尚未确认';
  if (event.state === 'dispatched') return activeRound ? '进行中' : '已发起，尚无回执';
  if (event.result_status === 'rejected') return '未通过检查';
  if (event.result_status === 'needs_input') return '需要补充信息';
  if (event.result_status === 'unavailable' || event.reason_code) return '未能完成';
  return event.result_status === 'success' ? '已完成' : '步骤已结束';
}
