/** 固定账号职责的展示文案；登录外壳与账号管理共用，不承担授权判断。 */
import type { AccountView } from '../api/client';

export const roleNames: Record<AccountView['role'], string> = {
  platform_admin: '平台管理员', organization_admin: '组织管理员', member: '普通成员'
};
