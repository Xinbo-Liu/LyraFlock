/** 账号认证边界与工作台应用壳的唯一入口。 */
import { AccountShell } from './shell/AccountShell';
import { lazyPage } from './shell/lazyPage';

const WorkbenchShell = lazyPage(() => import('./shell/WorkbenchShell').then(page => page.WorkbenchShell));

export function App() {
  return <AccountShell>{(client, accountControls) =>
    <WorkbenchShell client={client} accountControls={accountControls} />}</AccountShell>;
}
