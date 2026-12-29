/** 补充信息与部分交付标记随任务永久保留，关闭编排面板后仍可读到缺项。 */
import type { ReactNode } from 'react';
import type { TaskSummary } from '../api/client';

export function TaskBranch({ branch, failed, onOpen }: { branch?: TaskSummary['branch']; failed: boolean; onOpen?: ReactNode }) {
  if (!branch) return null;
  return <div className="task-branch">
    <small>协作步骤 · 第 {branch.attempt} 次</small>
    {failed && <div className="notice">请在原对话的“协作”中核对原因，再选择重做、替换材料或调整范围。
      {onOpen}
    </div>}
    {Boolean(branch.omissions?.length) && <p className="notice" role="note">
      <strong>部分交付</strong>　未纳入{branch.omissions!.join('、')}。以下内容仅依据已完成的步骤。
    </p>}
  </div>;
}
