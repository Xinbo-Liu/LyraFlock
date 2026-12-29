/** 知识域请求按客户端、登录代次、调用方归属和同类最新请求决定是否采用结果。 */
import type { KnowledgeSessionClient } from '../api/knowledgeClient';
import { useCallback, useEffect, useMemo, useRef } from 'react';

type RequestSelection = string | ((name: string) => boolean);

export function useKnowledgeRequests(client: KnowledgeSessionClient, owner: string) {
  const mounted = useRef(true);
  const identity = useRef({ client, generation: client.sessionGeneration, owner, key: Symbol() });
  const pending = useRef(new Map<string, AbortController>());
  const latest = { client, generation: client.sessionGeneration, owner, key: Symbol() };
  if (identity.current.client !== client || identity.current.generation !== latest.generation
      || identity.current.owner !== owner) identity.current = latest;
  const scope = identity.current;
  const abort = useCallback((selection?: RequestSelection) => {
    if (typeof selection === 'string') { pending.current.get(selection)?.abort(); pending.current.delete(selection); }
    else for (const [name, request] of pending.current) if (selection === undefined || selection(name)) {
      request.abort(); pending.current.delete(name);
    }
  }, []);
  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; abort(); };
  }, [abort]);
  useEffect(() => () => abort(), [scope, abort]);
  const cancel = useCallback((selection?: RequestSelection) => {
    if (scope === identity.current) abort(selection);
  }, [scope, abort]);
  const begin = useCallback((name: string) => {
    const controller = new AbortController();
    if (mounted.current && scope === identity.current && scope.generation === client.sessionGeneration) {
      abort(name); pending.current.set(name, controller);
    } else controller.abort();
    return {
      signal: controller.signal,
      current: () => mounted.current && scope === identity.current
        && scope.generation === client.sessionGeneration && !controller.signal.aborted
        && pending.current.get(name) === controller,
    };
  }, [client, scope, abort]);
  return useMemo(() => ({ begin, cancel, key: scope.key }), [begin, cancel, scope]);
}
