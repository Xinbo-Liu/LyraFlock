/** 把入口的加载状态限制在当前页面，导航、对话草稿及已打开的其他页面保持挂载。 */
import { lazy, Suspense, type ComponentType } from 'react';
import { PageNotice } from '../shared/PageLayout';

function LoadFailure() {
  return <PageNotice title="页面加载失败" message="请检查网络连接。刷新会清空未发送的内容，请先复制草稿。">
    <button type="button" className="control" onClick={() => window.location.reload()}>刷新页面</button>
  </PageNotice>;
}

export function lazyPage<Props extends object>(load: () => Promise<ComponentType<Props>>) {
  const Page = lazy(async () => ({ default: await load().catch(() => LoadFailure) }));
  return function DeferredPage(props: Props) {
    return <Suspense fallback={<p className="workspace-page page-notice muted" role="status">正在加载页面…</p>}>
      <Page {...props} />
    </Suspense>;
  };
}
