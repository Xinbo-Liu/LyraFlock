/** 顶层导航按工作区恢复，资源引用只在所属工作区解释。 */
// @vitest-environment jsdom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { expect, it, vi } from 'vitest';
import { readWorkbenchRoute, useWorkbenchRouter, workbenchHref } from './router';
import { materialViewerHref, materialTarget } from '../materials/viewerRoute';
import { conversationHref, workspaceTitles } from '../shared/workspaces';

it('所有已注册入口使用同一资料返回边界，回收站空间和聊天游标完整往返', () => {
  for (const workspace of Object.keys(workspaceTitles).filter(name => name !== 'preview')) {
    const returnTo = `#/${workspace}?space_ref=space%2Fone&conversation_id=chat%3Fone`;
    const href = materialViewerHref({ spaceRef: 'space', versionRef: 'version', returnTo });
    expect(materialTarget(new URLSearchParams(href.split('?')[1]))?.returnTo).toBe(returnTo);
  }
});

it.each(['https://example.com', '#/missing', '#/preview?space_ref=space', '#/chat/extra'])(
  '无效或循环的返回入口 %s 回落文件库', returnTo => {
    const parameters = new URLSearchParams({ space_ref: 'space', source_version_ref: 'version', return_to: returnTo });
    expect(materialTarget(parameters)?.returnTo).toBe('#/materials');
  });

it('显式工作区、编码任务引用及未知路径都有唯一解析结果', () => {
  const conversationId = 'chat/one?tab=#中文 &';
  const chat = '#/chat?conversation_id=chat%2Fone%3Ftab%3D%23%E4%B8%AD%E6%96%87+%26';
  expect(conversationHref(conversationId)).toBe(chat);
  expect(readWorkbenchRoute(workbenchHref({ workspace: 'chat', conversationId }))).toEqual({ workspace: 'chat', conversationId });
  expect(workbenchHref({ workspace: 'chat', conversationId, spaceRef: 'space/one' })).toBe(`${chat}&space_ref=space%2Fone`);
  expect(conversationHref('')).toBe('#/chat');
  expect(workbenchHref({ workspace: 'chat' })).toBe('#/chat');
  expect(readWorkbenchRoute('#/admin')).toEqual({ workspace: 'admin', knowledge: { page: 'use-conditions' } });
  expect(readWorkbenchRoute('#/evaluation')).toEqual({ workspace: 'evaluation', knowledge: { page: 'evaluation' } });
  expect(readWorkbenchRoute('#/tasks?task_ref=task%2Fone')).toEqual({ workspace: 'tasks', taskRef: 'task/one' });
  const selectedRound = { workspace: 'tasks', taskRef: 'task/one', roundNumber: 3 } as const;
  expect(workbenchHref(selectedRound)).toBe('#/tasks?task_ref=task%2Fone&round_number=3');
  expect(readWorkbenchRoute(workbenchHref(selectedRound))).toEqual(selectedRound);
  expect(readWorkbenchRoute('#/tasks?round_number=3')).toEqual({ workspace: 'tasks' });
  expect(readWorkbenchRoute('#/chat?conversation_id=chat%2Fone&task_ref=task_one'))
    .toEqual({ workspace: 'chat', conversationId: 'chat/one' });
  expect(readWorkbenchRoute('#/tasks?conversation_id=chat_one')).toEqual({ workspace: 'tasks' });
  expect(readWorkbenchRoute('#/chat?conversation_id=')).toEqual({ workspace: 'chat' });
  expect(readWorkbenchRoute('#/materials?task_ref=task_one')).toEqual({ workspace: 'materials', knowledge: { page: 'sources' } });
  expect(readWorkbenchRoute('#/missing?conversation_id=chat_one')).toEqual({ workspace: 'chat' });
});

it('发布地址刷新后恢复空间、资料及发布身份，不携带名称或草稿', () => {
  const href = workbenchHref({ workspace: 'admin', spaceRef: 'space/one', knowledge: { page: 'release',
    source: { spaceRef: 'space/one', sourceRef: 'source?one', label: '私有文件名' }, publicationRef: 'publication/one' } });
  expect(href).not.toContain('私有文件名');
  expect(readWorkbenchRoute(href)).toEqual({ workspace: 'admin', spaceRef: 'space/one', knowledge: { page: 'release',
    source: { spaceRef: 'space/one', sourceRef: 'source?one', label: '' }, publicationRef: 'publication/one' } });
});

it('OCR 策略详情有稳定地址，模型引用和用途只在模型工作区解释', () => {
  const route = { workspace: 'models', modelPurpose: 'ocr' } as const;
  expect(workbenchHref(route)).toBe('#/models?purpose=ocr');
  expect(readWorkbenchRoute(workbenchHref(route))).toEqual(route);
  expect(readWorkbenchRoute('#/models?model_ref=chat&purpose=ocr')).toEqual(route);
  expect(readWorkbenchRoute('#/models?model_ref=chat')).toEqual({ workspace: 'models', modelRef: 'chat' });
  expect(readWorkbenchRoute('#/ocr?purpose=ocr&model_ref=chat')).toEqual({ workspace: 'ocr' });
});

it('资料页面使用所属工作区，处理中心地址保留空间、筛选、分页及所选记录', () => {
  const route = { workspace: 'processing', spaceRef: 'space/one', knowledge: {
    page: 'operation', operationRef: 'operation/one', bucket: 'history', commandType: 'source.restore.v1',
    sourceRef: 'source?one', afterRef: 'cursor/one',
    evaluationReturn: { document: { spaceRef: 'space/one', sourceRef: 'source?two', label: '' },
      versionRef: 'build/two', afterRef: 'version-cursor/one' },
  } } as const;
  expect(readWorkbenchRoute(workbenchHref(route))).toEqual(route);
  const evaluation = { workspace: 'evaluation', spaceRef: 'space/one', knowledge: { page: 'document', section: 'evaluation',
    document: { spaceRef: 'space/one', sourceRef: 'source?one', label: '' }, subjectRef: 'build/one', afterRef: 'cursor/one' } } as const;
  expect(readWorkbenchRoute(workbenchHref(evaluation))).toEqual(evaluation);
  expect(readWorkbenchRoute('#/processing')).toEqual({ workspace: 'processing', knowledge: { page: 'operations' } });
  expect(readWorkbenchRoute(workbenchHref(route).replace('#/processing', '#/materials'))).toEqual(route);
  const pages = [
    ['#/materials?page=operations', { workspace: 'processing', knowledge: { page: 'operations' } }],
    ['#/processing?page=release&publication_ref=publication%2Fone', { workspace: 'admin',
      knowledge: { page: 'release', source: undefined, publicationRef: 'publication/one' } }],
    ['#/processing?page=sources', { workspace: 'materials', knowledge: { page: 'sources' } }],
    ['#/processing?page=evaluation', { workspace: 'evaluation', knowledge: { page: 'evaluation' } }],
  ] as const;
  for (const [href, expected] of pages) {
    const parsed = readWorkbenchRoute(href);
    expect(parsed).toEqual(expected);
    expect(workbenchHref(parsed)).toMatch(new RegExp(`^#/${expected.workspace}\\?`));
  }
  for (const [section, workspace] of [['versions', 'materials'], ['analysis', 'materials'],
    ['build', 'admin'], ['evaluation', 'evaluation']] as const) {
    expect(readWorkbenchRoute(`#/processing?page=document&space_ref=space%2Fone&source_ref=source%3Fone&section=${section}`))
      .toEqual({ workspace, spaceRef: 'space/one', knowledge: { page: 'document', section, subjectRef: undefined,
        document: { spaceRef: 'space/one', sourceRef: 'source?one', label: '' } } });
  }
});

it('未保存导航可取消，浏览器后退确认后保留原历史，前进仍恢复发布页面', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  window.history.replaceState(null, '', '#/materials');
  const host = document.createElement('div'), root = createRoot(host);
  let router!: ReturnType<typeof useWorkbenchRouter>, proceed: (() => void) | undefined;
  function Harness() { router = useWorkbenchRouter(); return null; }
  const settled = async (check: () => void) => act(async () => { await vi.waitFor(check); });
  try {
    await act(async () => root.render(<Harness />));
    await act(async () => router.navigate({ workspace: 'admin', spaceRef: 'space', knowledge: { page: 'release' } }));
    const release = window.location.hash;
    router.registerNavigationGuard(action => { proceed = action; });
    await act(async () => router.navigate({ workspace: 'tasks' }));
    expect(proceed).toBeTypeOf('function'); expect(window.location.hash).toBe(release);
    proceed = undefined; // 用户取消后既不改地址，也不产生新的历史条目。
    window.history.back();
    await settled(() => { expect(proceed).toBeTypeOf('function'); expect(window.location.hash).toBe(release); });
    await act(async () => proceed!());
    await settled(() => expect(router.route.workspace).toBe('materials'));
    router.registerNavigationGuard(null); window.history.forward();
    await settled(() => expect(router.route.knowledge?.page).toBe('release'));
    expect(window.location.hash).toBe(release);
  } finally { await act(async () => root.unmount()); window.history.replaceState(null, '', '/'); vi.unstubAllGlobals(); }
});

it('恢复历史位置时紧随 popstate 的 hashchange 不会清掉放行，也不会放行其他目标', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  window.history.replaceState(null, '', '#/ocr');
  const root = createRoot(document.createElement('div'));
  const go = vi.spyOn(window.history, 'go').mockImplementation(() => {});
  const guard = vi.fn((proceed: () => void) => proceed());
  let router!: ReturnType<typeof useWorkbenchRouter>;
  function Harness() { router = useWorkbenchRouter(); return null; }
  function arrive(hash: string, index: number) {
    window.history.replaceState({ workbenchPosition: index }, '', hash);
    window.dispatchEvent(new PopStateEvent('popstate', { state: window.history.state }));
    window.dispatchEvent(new HashChangeEvent('hashchange'));
  }
  try {
    await act(async () => root.render(<Harness />));
    router.registerNavigationGuard(guard);
    await act(async () => {
      arrive('#/recycle', 1);
      arrive('#/ocr', 0);
      arrive('#/recycle', 1);
    });
    expect(go.mock.calls).toEqual([[-1], [1]]);
    expect(guard).toHaveBeenCalledTimes(1);
    expect(router.route.workspace).toBe('recycle');
    await act(async () => {
      arrive('#/ocr', 0);
      arrive('#/recycle', 1);
      arrive('#/agents', 0);
    });
    expect(router.route.workspace).toBe('recycle');
    expect(go).toHaveBeenLastCalledWith(1);
  } finally {
    go.mockRestore();
    await act(async () => root.unmount());
    window.history.replaceState(null, '', '/'); vi.unstubAllGlobals();
  }
});

it('同地址的不同历史条目更新当前位置，后续 OCR 草稿仍可取消和确认后退', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  window.history.replaceState(null, '', '#/models');
  const host = document.createElement('div'), root = createRoot(host);
  let router!: ReturnType<typeof useWorkbenchRouter>, proceed: (() => void) | undefined;
  function Harness() { router = useWorkbenchRouter(); return null; }
  const settled = async (check: () => void) => act(async () => { await vi.waitFor(check); });
  try {
    await act(async () => root.render(<Harness />));
    await act(async () => router.navigate({ workspace: 'models', modelPurpose: 'ocr' }));
    await act(async () => router.navigate({ workspace: 'models' }));
    window.history.go(-2);
    await settled(() => expect(window.history.state.workbenchPosition).toBe(0));
    await act(async () => router.navigate({ workspace: 'models', modelPurpose: 'ocr' }));
    router.registerNavigationGuard(action => { proceed = action; });
    window.history.back();
    await settled(() => {
      expect(proceed).toBeTypeOf('function');
      expect(window.location.hash).toBe('#/models?purpose=ocr');
      expect(router.route.modelPurpose).toBe('ocr');
    });
    proceed = undefined;
    window.history.back();
    await settled(() => expect(proceed).toBeTypeOf('function'));
    await act(async () => proceed!());
    await settled(() => expect(router.route).toEqual({ workspace: 'models' }));
    router.registerNavigationGuard(null); window.history.forward();
    await settled(() => expect(router.route.modelPurpose).toBe('ocr'));
  } finally {
    await act(async () => root.unmount());
    window.history.replaceState(null, '', '/'); vi.unstubAllGlobals();
  }
});
