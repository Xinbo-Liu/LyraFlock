/** 补答草稿绑定完整问题身份；轮询只比较身份，不能替草稿换绑下一问题。 */
import type { MessageInteraction, TaskSummary, TaskRound } from '../api/client';

export type AnswerTaskTarget = Omit<Extract<MessageInteraction, { kind: 'answer_task' }>, 'answer'>;

export function taskInputTarget(task: TaskSummary | TaskRound | null | undefined): AnswerTaskTarget | null {
  if (task?.state !== 'waiting_input' || !task.question || !task.question_step_ref) return null;
  return { kind: 'answer_task', task_ref: task.task_ref, round_number: task.round_number,
    question_step_ref: task.question_step_ref, expected_revision: task.revision };
}

export function sameTaskInputTarget(original: AnswerTaskTarget, current: AnswerTaskTarget | null): boolean {
  return current !== null && original.task_ref === current.task_ref && original.round_number === current.round_number
    && original.question_step_ref === current.question_step_ref && original.expected_revision === current.expected_revision;
}
