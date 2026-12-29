/** 为会话选件和上传活动读取当前账户可见的活动版本与目录，按同一观察核对所选资料。 */
import { useEffect, useState } from 'react';
import { BusinessWorkbenchApiClient, BusinessWorkbenchApiError, type ActiveSourcesView, type SelectedSourceSummary } from '../api/client';

type CatalogState = {
  snapshot: ActiveSourcesView | null;
  summaries: Record<string, SelectedSourceSummary>;
  loading: boolean;
  loaded: number;
  total: number;
  error: string;
  notice: string;
};
const emptyCatalog: CatalogState = { snapshot: null, summaries: {}, loading: false,
  loaded: 0, total: 0, error: '', notice: '' };
export const activeSourceState = (snapshot: ActiveSourcesView) => snapshot.sources.map(item =>
  `${item.source_ref}:${item.source_version_ref}:${item.rights_valid === true}`).sort().join('\n');

export function useDocumentCatalog(client: Pick<BusinessWorkbenchApiClient, 'activeSources'>, conversationId: string,
  spaceRef: string, enabled: boolean, selectedRefs: readonly string[], full: boolean, refresh: number, verifySpace = false) {
  const selectedKey = selectedRefs.join('\n');
  const [state, setState] = useState<CatalogState>(emptyCatalog);
  const [scope, setScope] = useState({ client, conversationId, spaceRef, enabled, selectedKey, full, refresh });
  useEffect(() => {
    if (!enabled || !spaceRef || (!full && !selectedKey && !verifySpace)) {
      setState(emptyCatalog);
      setScope({ client, conversationId, spaceRef, enabled, selectedKey, full, refresh });
      return;
    }
    let active = true;
    let generation = 0;
    let request: AbortController | null = null;
    const stop = () => { generation += 1; request?.abort(); request = null; };
    const clear = () => setState(emptyCatalog);
    const read = async () => {
      stop(); clear();
      if (!active || document.hidden) return;
      const controller = new AbortController(); request = controller;
      const readingGeneration = generation;
      const isCurrent = () => active && generation === readingGeneration && !controller.signal.aborted && !document.hidden;
      setState({ ...emptyCatalog, loading: true });
      // 收录的资料版本或使用条件变化时最多重读一次；持续变化交给用户刷新，不混合不同观察。
      for (let attempt = 0; attempt < 2; attempt += 1) {
        try {
          const selected = selectedKey ? selectedKey.split('\n') : [];
          const initialRefs = full ? [] : selected.slice(0, 50);
          const snapshot = await client.activeSources(spaceRef, initialRefs, controller.signal);
          if (!isCurrent()) return;
          if (snapshot.space_ref !== spaceRef) throw new Error('space');
          const refs = full ? [...new Set([...selected, ...snapshot.sources.map(item => item.source_ref)])] : selected;
          let summaries = Object.fromEntries(snapshot.selected_sources.map(item => [item.source_ref, item]));
          setState({ snapshot, summaries, loading: initialRefs.length < refs.length,
            loaded: initialRefs.length, total: refs.length, error: '',
            notice: attempt ? '活动版本状态已变化，已重新核对当前文件集合。' : '' });
          let changed = false;
          for (let offset = initialRefs.length; offset < refs.length; offset += 50) {
            const batch = refs.slice(offset, offset + 50);
            const result = await client.activeSources(spaceRef, batch, controller.signal);
            if (!isCurrent()) return;
            if (result.space_ref !== spaceRef) throw new Error('space');
            if (result.active_knowledge_version_ref !== snapshot.active_knowledge_version_ref
              || activeSourceState(result) !== activeSourceState(snapshot)) { changed = true; break; }
            const returned = result.selected_sources;
            summaries = { ...summaries, ...Object.fromEntries(returned.map(item => [item.source_ref, item])) };
            setState({ snapshot, summaries, loading: offset + batch.length < refs.length,
              loaded: offset + batch.length, total: refs.length, error: '',
              notice: attempt ? '活动版本状态已变化，已重新核对当前文件集合。' : '' });
          }
          if (!changed) return;
          setState({ ...emptyCatalog, loading: true,
            notice: '活动版本状态已变化，正在重新核对文件集合。' });
          if (attempt === 1) throw new Error('version');
        } catch (reason) {
          if (!isCurrent()) return;
          const denied = reason instanceof BusinessWorkbenchApiError && [401, 403, 404].includes(reason.status);
          const message = denied ? '文件目录当前不可访问，请重新核对后刷新。'
            : reason instanceof Error && reason.message === 'version'
            ? '活动版本状态持续变化，请稍后刷新文件目录。'
            : '文件目录未完整读取，无法确认名称查询结果。请刷新重试。';
          setState(previous => ({ ...(denied ? emptyCatalog : previous), loading: false, error: message }));
          return;
        }
      }
    };
    const changed = () => { void read(); };
    const accountChanged = () => { active = false; stop(); clear(); };
    const dataChannel = new BroadcastChannel('lyraflock-workbench-data'); dataChannel.onmessage = changed;
    const accountChannel = new BroadcastChannel('lyraflock-workbench-account'); accountChannel.onmessage = accountChanged;
    setScope({ client, conversationId, spaceRef, enabled, selectedKey, full, refresh });
    void read(); document.addEventListener('visibilitychange', changed);
    return () => {
      active = false; stop(); dataChannel.close(); accountChannel.close();
      document.removeEventListener('visibilitychange', changed);
    };
  }, [client, conversationId, spaceRef, enabled, selectedKey, full, refresh, verifySpace]);
  const sameScope = scope.client === client && scope.conversationId === conversationId
    && scope.spaceRef === spaceRef && scope.enabled === enabled && scope.selectedKey === selectedKey
    && scope.full === full && scope.refresh === refresh && enabled && !document.hidden;
  return sameScope ? state : emptyCatalog;
}

export function documentAvailability(snapshot: ActiveSourcesView | null, item: SelectedSourceSummary | undefined,
  sourceRef: string, loading: boolean, explicitlySelected = false, requiredVersion?: string) {
  if (loading && !item) return { available: false, status: '正在核对名称与状态' };
  if (!snapshot) return { available: false, status: '状态暂不可核对' };
  if (requiredVersion && item && ['recycled', 'revoked'].includes(item.state))
    return { available: false, status: '文件当前不可读取，请核对处理或回收状态' };
  if (requiredVersion && !item?.current_source_version_ref) return { available: false, status: '需核对当前访问权限' };
  if (requiredVersion && item?.current_source_version_ref !== requiredVersion) {
    return { available: false, status: '本次上传版本已被替代' };
  }
  const members = snapshot.sources.filter(source => source.source_ref === sourceRef
    && (!requiredVersion || source.source_version_ref === requiredVersion));
  if (!snapshot.active_knowledge_version_ref || !members.length) return { available: false, awaitingActivation: true, status: '未进入活动版本' };
  if (!item) return explicitlySelected && members.some(member => member.rights_valid === true)
    ? { available: true, status: '活动版本可用，目录名称暂不可读' }
    : { available: false, status: '状态暂不可核对' };
  if (item.state !== 'readable') return { available: false, status: '文件当前不可读取，请核对处理或回收状态' };
  const usableMembers = members.filter(member => member.rights_valid === true
    && (member.source_version_ref !== item.current_source_version_ref || item.rights_state === 'confirmed'));
  if (item.active_rights_valid !== true || !usableMembers.length) return { available: false, status: '活动版本访问权限或使用条件已失效' };
  if (!usableMembers.some(member => member.source_version_ref === item.current_source_version_ref)) {
    return { available: true, status: members.some(member => member.source_version_ref === item.current_source_version_ref)
      ? '活动旧版仍可使用，当前版暂不可用' : '活动旧版仍可使用，新版未收录' };
  }
  return { available: true, current: usableMembers.length === 1, status: usableMembers.length > 1
    ? '多个文件版本已收录，将使用其中当前可用的版本' : '当前文件版本可用' };
}
