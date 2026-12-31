/** 验证首页和各会话的草稿相互独立，协作后返回首页仍按最新选择发送。 */
// @vitest-environment jsdom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import { WorkbenchShell } from '../shell/WorkbenchShell';
import { ConversationPage } from './ConversationPage';
import { KnowledgeActivityProvider } from '../knowledge/KnowledgeActivity';
import { BusinessWorkbenchApiClient, type BootstrapData, type ConversationDetail,
  type MessageKnowledge, type UploadDetails } from '../api/client';
import { catalogFixture, fixtureRef, spaceFixture } from '../knowledge/catalog.test-support';
import { workbenchInputLimits } from '../api/contract.generated';
import { BusinessWorkbenchApiError } from '../api/responseErrors';
import { mockDialogMethods } from '../shared/browser.test-support';

vi.mock('./MessageFiles', () => ({
  MessageFiles: ({ value, onChange, onSelectionReadinessChange, disabled }: { value: MessageKnowledge; disabled: boolean;
    onSelectionReadinessChange?: (ready: boolean, checking: boolean) => void;
    onChange: (value: MessageKnowledge) => void }) => <><button data-testid="knowledge-choice" disabled={disabled}
      onClick={() => onChange({ mode: 'auto', space_ref: 'space-A', source_refs: ['source-A'] })}>
      {JSON.stringify(value)}
    </button>
    <button data-testid="knowledge-b" disabled={disabled}
      onClick={() => onChange({ mode: 'auto', space_ref: 'space-A', source_refs: ['source-B'] })}>选文档 B</button>
    <button data-testid="knowledge-off" disabled={disabled} onClick={() => onChange({ mode: 'disabled' })}>关闭检索</button>
    <button data-testid="maximum-selection" disabled={disabled} onClick={() => onChange({ mode: 'auto', space_ref: 'space-A',
      source_refs: Array.from({ length: 50 }, (_, index) => `source-${index}`) })}>选满 50 份</button>
    <button data-testid="verified-knowledge" onClick={() => onSelectionReadinessChange?.(true, false)}>完成资料核对</button>
    <button data-testid="checking-knowledge" onClick={() => onSelectionReadinessChange?.(false, true)}>模拟资料核对</button>
    <button data-testid="expired-knowledge" onClick={() => onSelectionReadinessChange?.(false, false)}>模拟资料失效</button></>
}));

vi.mock('../knowledge/KnowledgeWorkbench', () => ({
  KnowledgeWorkbench: ({ onSpaceChange, selectedSpace, onRouteChange, onChooseFile }: {
    onSpaceChange: (value: string) => void; selectedSpace: string;
    onChooseFile: (spaceRef: string, sourceRef: string) => void;
    onRouteChange: (route: { page: 'document'; section: 'versions';
      document: { spaceRef: string; sourceRef: string; label: string } }) => void }) => <>
    <button data-testid="browse-other-space" onClick={() => onSpaceChange('space-B')}>
      浏览另一空间：{selectedSpace}
    </button>
    <button data-testid="open-document" onClick={() => onRouteChange({ page: 'document', section: 'versions',
      document: { spaceRef: 'space-B', sourceRef: 'source-B', label: '测试资料' } })}>查看详情</button>
    <button data-testid="append-document" onClick={() => onChooseFile('space-A', 'source-C')}>追加同空间文件</button>
    <button data-testid="replace-document" onClick={() => onChooseFile('space-B', 'source-B')}>选择另一空间文件</button>
  </>
}));

afterEach(() => {
  vi.restoreAllMocks(); vi.unstubAllGlobals(); document.body.replaceChildren(); window.history.replaceState(null, '', '/');
});

function setupWorkbench(surface: 'shell' | 'chat' = 'shell', agents = false) {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  vi.stubGlobal('URL', class extends URL {
    static createObjectURL = vi.fn(() => 'blob:attachment-preview');
    static revokeObjectURL = vi.fn();
  });
  vi.stubGlobal('BroadcastChannel', class { onmessage: (() => void) | null = null; postMessage() {} close() {} });
  const client = new BusinessWorkbenchApiClient();
  vi.spyOn(client, 'plugins').mockResolvedValue({ items: [] });
  vi.spyOn(client, 'mcpPreferences').mockResolvedValue({ plugin_ids: [] });
  const bootstrap: BootstrapData = { agents_enabled: agents, display_timezone: 'Asia/Shanghai', status: 'ready',
    username: 'developer', csrf_header: 'X-Workbench-CSRF', csrf_token: 'test-csrf', knowledge_configured: true,
    knowledge_query_available: true, limited_reasons: [], capabilities: { catalog_ref: 'test', summary: '', items: [] },
    readiness: { status: 'ready', checks: [] } };
  vi.spyOn(client, 'bootstrap').mockResolvedValue(bootstrap);
  vi.spyOn(client, 'listConversations').mockResolvedValue({ conversations: [{ conversation_id: 'conversation-A',
    title: '文档测试', message_count: 0 }], has_more: false, limit: 50 });
  vi.spyOn(client, 'readConversation').mockResolvedValue({ conversation_id: 'conversation-A', context_snapshot_ref: 'context',
    context_snapshot_hash: 'hash', audit_ref: 'audit', message_limit: 100, messages_has_more: false,
    next_before_message_id: null, messages: [] });
  vi.spyOn(client, 'messageFeedback').mockResolvedValue({ conversation_id: 'A', created_at: '2026-10-09T00:00:00Z', trace_id: null });
  const send = vi.spyOn(client, 'sendMessage').mockResolvedValue({ conversation_id: 'conversation-A',
    message_id: 'reply-A', finish_reason: 'completed' });
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  const render = () => act(async () => root.render(surface === 'shell'
    ? <WorkbenchShell client={client} accountControls={null} />
    : <KnowledgeActivityProvider client={client}>
        <ConversationPage client={client} bootstrap={bootstrap} visible knowledge={{ mode: 'auto' }}
          setKnowledge={vi.fn()} openLibrary={vi.fn()} onOpenLogs={vi.fn()} openTasks={vi.fn()} example={null} />
      </KnowledgeActivityProvider>));
  const click = (selector: string) => act(async () => host.querySelector<HTMLButtonElement>(selector)!.click());
  const library = async () => {
    await click('.primary-links button[aria-controls="rail-library"]');
    await click('#rail-library a[href="#/materials"]');
    await act(async () => { await vi.dynamicImportSettled(); });
  };
  const chat = () => click('.primary-links a[href="#/chat"]');
  const choice = () => JSON.parse(host.querySelector('[data-testid="knowledge-choice"]')!.textContent!) as MessageKnowledge;
  return { client, bootstrap, host, root, render, click, library, chat, choice, send };
}

it.each(['指定文档', '关闭检索', '从 B 改选 A', '普通切换'] as const)('首页草稿在返回后按最新范围发送：%s', async scenario => {
  const { client, bootstrap, host, root, render, click, choice, send } = setupWorkbench('shell', true);
  mockDialogMethods();
  bootstrap.parallel_task_limit = 2;
  const profile = { name: '整理助手', description: '整理资料' };
  vi.spyOn(client, 'agents').mockResolvedValue({ items: [{
    agent_id: 'writing', scope: 'platform', can_use: true, can_manage: false, enabled: true, favorite: false,
    organization_ref: null, owner_ref: null, last_used_at: null, profile, published_profile: profile,
    version: 1, published_version: 1, revision: 1
  }], tool_refs: [], scopes: [], collaboration_enabled: true });
  vi.spyOn(client, 'conversationAgent').mockResolvedValue({ revision: 0, choice: null });
  vi.spyOn(client, 'tasks').mockResolvedValue({ items: [] });
  vi.spyOn(client, 'collaborations').mockResolvedValue({ items: [] });
  const created = { context_snapshot_ref: 'context', context_snapshot_hash: 'hash', audit_ref: 'audit' };
  const create = vi.spyOn(client, 'createConversation').mockResolvedValue({ ...created, conversation_id: 'conversation-A' });
  if (scenario !== '普通切换') create.mockResolvedValueOnce({ ...created, conversation_id: 'collaboration' });
  vi.mocked(client.readConversation).mockImplementation(async id => ({ ...created, conversation_id: id,
    message_limit: 100, messages_has_more: false, next_before_message_id: null, messages: [] }));
  const start = vi.spyOn(client, 'startCollaboration').mockImplementation(async (id, plan) => ({
    conversation_id: id, group_ref: 'group', revision: 1, plan, nodes: [], state: 'running',
    created_at: '2026-10-09T00:00:00Z', updated_at: '2026-10-09T00:00:00Z'
  }));
  const input = () => host.querySelector<HTMLTextAreaElement>('.composer-text')!;
  const disabled = scenario === '关闭检索';
  const expected = disabled ? { mode: 'disabled' } : { mode: 'auto', space_ref: 'space-A', source_refs: ['source-A'] };
  try {
    await render();
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(input(), '整理清单');
      input().dispatchEvent(new Event('input', { bubbles: true }));
    });
    if (scenario === '从 B 改选 A') {
      await click('[data-testid="knowledge-b"]');
      await click('.conversation-item'); await click('.new-chat-button');
      expect(choice().source_refs).toEqual(['source-B']);
    }
    await click(disabled ? '[data-testid="knowledge-off"]' : '[data-testid="knowledge-choice"]');
    if (scenario === '普通切换') {
      await click('.conversation-item');
      expect(choice()).toEqual({ mode: 'auto' });
    } else {
      await act(async () => {
        const select = host.querySelector<HTMLSelectElement>('.agent-selector select')!;
        select.value = 'mode:collaborate'; select.dispatchEvent(new Event('change', { bubbles: true }));
      });
      await act(async () => [...document.querySelectorAll('button')].find(item => item.textContent === '开始协作')!.click());
      expect(start).toHaveBeenCalledOnce();
      expect(choice()).toEqual(expected);
      await act(async () => document.querySelector<HTMLButtonElement>('[aria-label="关闭协作"]')!.click());
    }
    expect(input().value).toBe('');
    await click('.new-chat-button');
    expect(input().value).toBe('整理清单');
    expect(choice()).toEqual(expected);
    expect(send).not.toHaveBeenCalled();
    if (!disabled) {
      expect(host.querySelector<HTMLButtonElement>('.send-button')?.disabled).toBe(true);
      await click('[data-testid="verified-knowledge"]');
    }
    await click('.send-button');
    expect(send).toHaveBeenCalledOnce();
    expect(send.mock.calls[0].slice(0, 4)).toEqual(['conversation-A', '整理清单', expect.any(String), expected]);
  } finally { await act(async () => root.unmount()); }
});

/** 开启目录时，空白页仍不创建会话，草稿身份与实际发布身份不得混用。 */
it('首页选择已发布版，范围仅收紧本条选件，同会话后续切换不丢草稿', async () => {
  const { client, host, root, render, click, send } = setupWorkbench('shell', true);
  const profile = { name: '已发布', description: '说明', suggestions: ['保留这份问题'] };
  const published = { agent_id: 'sample_agent', version: 2, preview: false };
  const select = vi.spyOn(client, 'selectAgent').mockResolvedValue({ revision: 2, choice: null });
  vi.spyOn(client, 'conversationAgent').mockResolvedValue({ revision: 1, choice: published });
  vi.spyOn(client, 'agents').mockResolvedValue({ items: [{
    agent_id: 'sample_agent', scope: 'personal', organization_ref: 'org', owner_ref: 'me', revision: 4,
    version: 3, published_version: 2, enabled: true, can_manage: true, can_use: true, favorite: false,
    last_used_at: null, profile: { ...profile, name: '自己的内部草稿' }, published_profile: profile,
    published_usage: { allow_attachments: false, knowledge: 'disabled', allowed_mcp: [] }
  }], tool_refs: [], scopes: ['personal'] });
  vi.mocked(client.mcpPreferences).mockResolvedValue({ plugin_ids: ['not_granted'] });
  const create = vi.spyOn(client, 'createConversation').mockResolvedValue({ conversation_id: 'conversation-A',
    context_snapshot_ref: 'context', context_snapshot_hash: 'hash', audit_ref: 'audit' });
  try {
    await render();
    const chooser = () => host.querySelector<HTMLSelectElement>('.agent-selector select')!;
    expect(chooser().textContent).not.toContain('内部草稿');
    await click('.agent-card');
    await click('.agent-welcome button');
    expect(create).not.toHaveBeenCalled();
    expect(chooser().value).toBe('sample_agent');
    expect(select).not.toHaveBeenCalled();
    await click('.send-button');
    expect(create).toHaveBeenCalledOnce();
    expect(send.mock.calls[0]).toMatchObject({ 0: 'conversation-A', 1: '保留这份问题',
      3: { mode: 'disabled' }, 7: { plugin_ids: [] }, 9: { agent: published, agent_revision: 0 } });
    const input = host.querySelector<HTMLTextAreaElement>('.composer textarea')!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(input, '切换后保留');
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await act(async () => {
      const field = chooser();
      field.value = ''; field.dispatchEvent(new Event('change', { bubbles: true }));
    });
    expect(select).toHaveBeenCalledWith('conversation-A', null, 1, expect.any(AbortSignal));
    expect(input.value).toBe('切换后保留');
    expect(chooser().value).toBe('');
  } finally { await act(async () => root.unmount()); }
});

function prepareWeb() {
  const setup = setupWorkbench('chat');
  const { client, bootstrap, host } = setup;
  bootstrap.parallel_task_limit = 3;
  bootstrap.web = { policy_ref: 'policy_a', provider: 'Tavily', review: true, auto: true,
    sites: [{ site_ref: 'site_a', host: 'docs.example.com' }], notice: '服务商可能留存检索词。' };
  vi.spyOn(client, 'tasks').mockResolvedValue({ items: [] });
  vi.spyOn(client, 'createConversation').mockResolvedValue({ conversation_id: 'conversation-A',
    context_snapshot_ref: 'context', context_snapshot_hash: 'hash', audit_ref: 'audit' });
  const select = (value: string, index = 0) => act(async () => {
    const field = host.querySelectorAll<HTMLSelectElement>('[aria-label="本条网页检索"] select')[index];
    field.value = value; field.dispatchEvent(new Event('change', { bubbles: true }));
  });
  const type = () => act(async () => {
    const field = host.querySelector<HTMLTextAreaElement>('.composer-text')!;
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(field, '核实公开文档');
    field.dispatchEvent(new Event('input', { bubbles: true }));
  });
  return { ...setup, type, select };
}

it.each(['review', 'auto'] as const)('网页检索 %s 关闭本次并行并跳过未就绪的 MCP，保留知识库和普通附件', async mode => {
  const { client, root, host, render, type, select, click, send } = prepareWeb();
  vi.mocked(client.mcpPreferences).mockImplementation(() => new Promise(() => {}));
  vi.spyOn(client, 'uploadAttachment').mockResolvedValue('private-image');
  try {
    await render(); await type();
    expect(host.querySelector<HTMLSelectElement>('[aria-label="本条网页检索"] select')!.value).toBe('off');
    if (mode === 'auto') await act(async () => {
      const picker = host.querySelector<HTMLInputElement>('[aria-label="添加会话附件"]')!;
      Object.defineProperty(picker, 'files', { value: [pngFile('设备.png')] });
      picker.dispatchEvent(new Event('change', { bubbles: true }));
    });
    await select(mode); await select('site_a', 1);
    expect(host.querySelector('.composer-scope')?.textContent).toContain('docs.example.com');
    await click('.send-button');
    expect(send).toHaveBeenCalledExactlyOnceWith('conversation-A', '核实公开文档', expect.any(String), { mode: 'auto' },
      { kind: 'new_task', expected_control_version: 'empty' }, undefined, undefined, undefined,
      mode === 'auto' ? ['private-image'] : undefined, { parallel: false }, { mode, policy_ref: 'policy_a', site_ref: 'site_a' });
  } finally { await act(async () => root.unmount()); }
});

it('联网提交未获受理时保留问题，编辑或按 Enter 不能静默切回普通任务', async () => {
  const { client, host, root, render, type, select, click, send } = prepareWeb();
  vi.mocked(client.readConversation).mockResolvedValue({ conversation_id: 'conversation-A', context_snapshot_ref: 'context',
    context_snapshot_hash: 'hash', audit_ref: 'audit', message_limit: 100, messages_has_more: false,
    next_before_message_id: null, messages: [], task_control: { version: 'revision_2' },
    submission: { status: 'failed', accepted_at: '2026-10-11T00:00:00Z', user_message_id: null, assistant_message_id: null } });
  send.mockRejectedValueOnce(new BusinessWorkbenchApiError('范围失效', 'TASK_CONFLICT', '', 409));
  try {
    await render(); await type(); await select('auto'); await select('site_a', 1); await click('.send-button');
    const input = host.querySelector<HTMLTextAreaElement>('.composer-text')!;
    expect(input.value).toBe('核实公开文档');
    const mcp = () => host.querySelector<HTMLFieldSetElement>('.mcp-message-selection')!;
    expect(mcp().disabled).toBe(true);
    expect(host.querySelector('.attachment-menu')?.textContent).not.toContain('存入文件库');
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(input, '核实其他公开文档');
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
    expect(host.querySelector<HTMLButtonElement>('.send-button')!.disabled).toBe(true);
    await act(async () => { input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true })); });
    expect(send).toHaveBeenCalledTimes(1);
    await select('off');
    expect(mcp().disabled).toBe(false);
    expect(host.querySelector('.attachment-menu')?.textContent).toContain('存入文件库');
    await click('.send-button');
    expect(send).toHaveBeenCalledTimes(2);
    expect(send.mock.calls[1][2]).not.toBe(send.mock.calls[0][2]);
    expect(send.mock.calls[1][4]).toEqual({ kind: 'new_task' });
    expect(send.mock.calls[1][9]).toEqual({ parallel: true });
    expect(send.mock.calls[1][10]).toBeUndefined();
  } finally { await act(async () => root.unmount()); }
});

it('选定网站消失时禁止发送，不把原授权降为不限站，明确关闭后恢复原有并行和 MCP', async () => {
  const { bootstrap, host, root, render, type, select, click, send } = prepareWeb();
  try {
    await render(); await type(); await select('auto'); await select('site_a', 1);
    bootstrap.web!.sites = []; await render();
    expect(host.querySelector<HTMLButtonElement>('.send-button')?.disabled).toBe(true);
    await click('.send-button');
    expect(send).not.toHaveBeenCalled();
    await click('[aria-label="本条网页检索"] button'); await click('.send-button');
    expect(send).toHaveBeenCalledExactlyOnceWith('conversation-A', '核实公开文档', expect.any(String), { mode: 'auto' },
      { kind: 'new_task' }, undefined, undefined, { plugin_ids: [] }, undefined, { parallel: true });
  } finally { await act(async () => root.unmount()); }
});

function pngFile(name: string) {
  const pixels = Uint8Array.from(atob('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jF00AAAAASUVORK5CYII='), c => c.charCodeAt(0));
  return new File([pixels], name, { type: 'image/png' });
}

it('整批图片校验通过才创建会话和上传，移除坏图后可用原草稿发送', async () => {
  const { client, host, root, render, click, send } = setupWorkbench('chat');
  const create = vi.spyOn(client, 'createConversation').mockResolvedValue({ conversation_id: 'conversation-A',
    context_snapshot_ref: 'context', context_snapshot_hash: 'hash', audit_ref: 'audit' });
  const upload = vi.spyOn(client, 'uploadAttachment').mockResolvedValue('private-image');
  const catalog = vi.spyOn(client, 'catalog');
  try {
    await render();
    const file = pngFile('receipt.png'), invalid = new File(['不可读的图片头'], 'bad.png', { type: 'image/png' });
    await act(async () => {
      const picker = host.querySelector<HTMLInputElement>('[aria-label="添加会话附件"]')!;
      Object.defineProperty(picker, 'files', { value: [file, new File(['%PDF-1.7'], 'optional.pdf', { type: 'application/pdf' }), invalid] });
      picker.dispatchEvent(new Event('change', { bubbles: true }));
    });
    expect(host.querySelector('[aria-label="待发送附件"]')?.textContent).toContain(file.name);
    const openFiles = () => [...host.querySelectorAll('.draft-file-options:not([hidden]) input')].map(input => input.getAttribute('aria-label'));
    expect(openFiles()).toEqual([]);
    await click('[aria-label="更多附件操作 · receipt.png"]');
    expect(openFiles()).toEqual(['替换 receipt.png']);
    await click('[aria-label="更多附件操作 · optional.pdf"]');
    expect(openFiles()).toEqual(['替换 optional.pdf']);
    expect(create).not.toHaveBeenCalled(); expect(upload).not.toHaveBeenCalled();
    expect(send).not.toHaveBeenCalled(); expect(catalog).not.toHaveBeenCalled();
    await click('.send-button');
    expect(host.querySelector('.chat-composer-region [role="alert"]')?.textContent).toContain(invalid.name);
    expect(create).not.toHaveBeenCalled(); expect(upload).not.toHaveBeenCalled(); expect(send).not.toHaveBeenCalled();
    await click('[aria-label="移除 optional.pdf"]');
    expect(openFiles()).toEqual([]);
    expect(host.querySelector('.chat-composer-region [role="alert"]')?.textContent).toContain(invalid.name);
    await click('[aria-label="移除 bad.png"]');
    await click('.send-button');
    expect(create).toHaveBeenCalledOnce();
    expect(upload).toHaveBeenCalledWith('conversation-A', file, expect.any(String));
    expect(send.mock.calls[0]?.at(-1)).toEqual(['private-image']);
    expect(catalog).not.toHaveBeenCalled();
  } finally { await act(async () => root.unmount()); }
});

it('粘贴文件和正文各接收一次，无名截图补齐文件名，纯文本仍交给浏览器', async () => {
  const { client, host, root, render } = setupWorkbench('chat');
  const upload = vi.spyOn(client, 'uploadAttachment'), catalog = vi.spyOn(client, 'catalog');
  try {
    await render();
    const input = host.querySelector<HTMLTextAreaElement>('.composer-text')!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(input, '前后');
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
    input.setSelectionRange(1, 1);
    const file = new File(['pixels'], '', { type: 'image/png' });
    const paste = new Event('paste', { bubbles: true, cancelable: true });
    Object.defineProperty(paste, 'clipboardData', { value: { items: [{ kind: 'file', getAsFile: () => file }],
      files: [file], getData: () => '问题' } });
    await act(async () => input.dispatchEvent(paste));
    expect(paste.defaultPrevented).toBe(true); expect(input.value).toBe('前问题后');
    expect(host.querySelectorAll('[aria-label="待发送附件"] > li')).toHaveLength(1);
    expect(host.querySelector('[aria-label="待发送附件"]')?.textContent).toContain('剪贴板图片.png');
    expect(upload).not.toHaveBeenCalled(); expect(catalog).not.toHaveBeenCalled();
    const textPaste = new Event('paste', { bubbles: true, cancelable: true });
    Object.defineProperty(textPaste, 'clipboardData', { value: { items: [], files: [], getData: () => 'https://example.com' } });
    await act(async () => input.dispatchEvent(textPaste));
    expect(textPaste.defaultPrevented).toBe(false);
  } finally { await act(async () => root.unmount()); }
});

it('粘贴和拖放读取失败时指向可见的附件菜单项', async () => {
  const { host, root, render } = setupWorkbench('chat');
  try {
    await render();
    const label = host.querySelector('[aria-label="添加会话附件"]')!.closest('label')!.textContent;
    expect(label).toBe('添加到本条消息');
    for (const type of ['paste', 'drop']) {
      const event = new Event(type, { bubbles: true, cancelable: true });
      Object.defineProperty(event, type === 'paste' ? 'clipboardData' : 'dataTransfer', {
        value: { items: [{ kind: 'file', getAsFile: () => null }], files: [] }
      });
      await act(async () => host.querySelector(type === 'paste' ? '.composer-text' : '.composer')!.dispatchEvent(event));
      const error = host.querySelector('.chat-composer-region [role="alert"]')?.textContent;
      expect(error).toContain(type === 'paste' ? '剪贴板' : '拖放');
      expect(error).toContain(`「${label}」`);
    }
  } finally { await act(async () => root.unmount()); }
});

it('选择、拖放和粘贴共用限额，拒收新文件时保留已有问题和附件', async () => {
  const { client, host, root, render } = setupWorkbench('chat');
  const upload = vi.spyOn(client, 'uploadAttachment');
  try {
    await render();
    const files = Array.from({ length: 7 }, (_, index) => new File(['pixels'], `${index}.png`, { type: 'image/png' }));
    await act(async () => {
      const picker = host.querySelector<HTMLInputElement>('[aria-label="添加会话附件"]')!;
      Object.defineProperty(picker, 'files', { value: files, configurable: true });
      picker.dispatchEvent(new Event('change', { bubbles: true }));
    });
    const drop = new Event('drop', { bubbles: true, cancelable: true });
    Object.defineProperty(drop, 'dataTransfer', { value: { items: [], files: files.slice(0, 2) } });
    await act(async () => host.querySelector('.composer')!.dispatchEvent(drop));
    expect(drop.defaultPrevented).toBe(true);
    expect(host.textContent).toContain('每条消息最多附带 8 份文件');
    expect(host.querySelectorAll('[aria-label="待发送附件"] > li')).toHaveLength(7);
    const oversized = new File(['pixels'], 'large.png', { type: 'image/png' });
    Object.defineProperty(oversized, 'size', { value: workbenchInputLimits.attachmentBytes + 1 });
    const paste = new Event('paste', { bubbles: true, cancelable: true });
    Object.defineProperty(paste, 'clipboardData', { value: { items: [], files: [oversized], getData: () => '保留的问题' } });
    await act(async () => host.querySelector('.composer-text')!.dispatchEvent(paste));
    const alert = host.querySelector('.chat-composer-region [role="alert"]')!;
    expect(alert.textContent).toContain(oversized.name);
    expect(alert.textContent).toContain('单个附件不能超过 64 MiB');
    expect(host.textContent).not.toContain('重新读取本次会话');
    expect(host.querySelector<HTMLTextAreaElement>('.composer-text')!.value).toBe('保留的问题');
    expect(host.querySelectorAll('[aria-label="待发送附件"] > li')).toHaveLength(7);
    expect(upload).not.toHaveBeenCalled();
  } finally { await act(async () => root.unmount()); }
});

it('部分附件上传失败后只补传失败项，并沿用各文件登记身份', async () => {
  const { client, host, root, render, click, send } = setupWorkbench('chat');
  const create = vi.spyOn(client, 'createConversation').mockResolvedValue({ conversation_id: 'conversation-A',
    context_snapshot_ref: 'context', context_snapshot_hash: 'hash', audit_ref: 'audit' });
  const upload = vi.spyOn(client, 'uploadAttachment').mockResolvedValueOnce('first-ref')
      .mockRejectedValueOnce(new BusinessWorkbenchApiError('请求体不符合契约', 'REQUEST_BODY_INVALID', 'trace_upload', 400,
        { field: 'content', content: '图片超过像素上限，请拆分后重新添加。' })).mockResolvedValueOnce('second-ref');
  try {
    await render();
    await act(async () => {
      const picker = host.querySelector<HTMLInputElement>('[aria-label="添加会话附件"]')!;
      Object.defineProperty(picker, 'files', { value: [pngFile('first.png'), pngFile('second.png')] });
      picker.dispatchEvent(new Event('change', { bubbles: true }));
    });
    await click('.send-button');
    expect(send).not.toHaveBeenCalled(); expect(upload).toHaveBeenCalledTimes(2);
    expect(host.querySelector('.attachment-menu summary')?.getAttribute('aria-description')).toBe('本条消息已添加 2 份会话附件');
    expect(host.querySelector('.attachment-menu summary small')?.textContent).toBe('2');
    const alert = host.querySelector('.chat-composer-region [role="alert"]')!;
    expect(alert.textContent).toContain('图片超过像素上限，请拆分后重新添加。');
    expect(alert.querySelector('details')?.open).toBe(false);
    expect(host.textContent).not.toContain('重新读取本次会话');
    expect(host.querySelectorAll('[aria-label="待发送附件"] > li')).toHaveLength(2);
    await click('.send-button');
    expect(create).toHaveBeenCalledOnce(); expect(upload).toHaveBeenCalledTimes(3);
    expect(upload.mock.calls[2]).toEqual(upload.mock.calls[1]);
    expect(send).toHaveBeenCalledOnce(); expect(send.mock.calls[0].at(-1)).toEqual(['first-ref', 'second-ref']);
  } finally { await act(async () => root.unmount()); }
});

it.each(['已有对话', '空白对话', '上传中切换', '更换入库文件', '空白草稿更换入库文件'] as const)('从%s输入区上传到尚无活动版本的空间，问题留在发起对话', async scenario => {
  const { client, host, root, render, click, send } = setupWorkbench();
  const id = 'conversation-A', text = '这份报告批准了多少预算？';
  const existing = scenario !== '空白对话' && scenario !== '空白草稿更换入库文件', switchAway = scenario === '上传中切换';
  const replacing = scenario.includes('更换入库文件');
  vi.mocked(client.readConversation).mockResolvedValue({ conversation_id: id, context_snapshot_ref: 'context',
    context_snapshot_hash: 'hash', audit_ref: 'audit', messages: [], task_control: { version: 'upload-seen' } });
  const stagedFiles = [new File(['%PDF-1.7 实际正文'], '报告.pdf', { type: 'application/pdf' })];
  if (replacing) stagedFiles.push(new File(['%PDF-1.7 尚未提交'], '附件.pdf', { type: 'application/pdf' }));
  if (existing) window.history.replaceState(null, '', '#/chat?conversation_id=' + id);
  const space = spaceFixture({ active_knowledge_version_ref: null });
  const publicSpace = spaceFixture({ space_ref: fixtureRef(9), audience_kind: 'platform_public' });
  const spaces = [space, publicSpace];
  if (scenario === '已有对话') spaces.push(spaceFixture({ space_ref: fixtureRef(10) }));
  const catalog = vi.spyOn(client, 'catalog').mockImplementation(async view =>
    catalogFixture(view, { items: view === 'spaces' ? spaces : [] }));
  const create = vi.spyOn(client, 'createConversation').mockResolvedValue({ conversation_id: id,
    audit_ref: 'audit', context_snapshot_ref: 'context', context_snapshot_hash: 'hash' });
  let upload!: UploadDetails;
  vi.spyOn(client, 'createUpload').mockImplementation(async (spaceRef, request) => {
    upload = { request, space_ref: spaceRef, upload_ref: fixtureRef(8), operation_ref: request.operation_ref,
      expected_access_revision: request.expected_access_revision, filename: request.filename, size_bytes: request.size_bytes,
      revision: 1, state: 'awaiting_content', content_digest: null, failure_code: null, expires_at: '2100-01-01T00:00:00Z' };
    return upload;
  });
  let acknowledge!: (value: UploadDetails) => void;
  vi.spyOn(client, 'receiveUpload').mockImplementation(() => new Promise(resolve => { acknowledge = resolve; }));
  const question = vi.spyOn(client, 'sendUploadQuestion').mockResolvedValue({ conversation_id: id, message_id: 'received',
    finish_reason: 'task_handoff', display: { cards: [{ card_ref: 'card', title: '查看任务', text: '等待启用',
      task_ref: 'task', task_round_number: 1 }] } });
  try {
    await render();
    const initialRoute = window.location.hash;
    for (const dialog of host.querySelectorAll<HTMLDialogElement>('dialog')) Object.defineProperties(dialog, {
      showModal: { value: () => { dialog.open = true; } }, close: { value: () => { dialog.open = false; } },
    });
    const input = host.querySelector<HTMLTextAreaElement>('.composer-text')!;
    const typeQuestion = (value: string) => act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(input, value);
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await typeQuestion(text);
    if (existing || replacing) await act(async () => {
      const picker = host.querySelector<HTMLInputElement>('[aria-label="添加会话附件"]')!;
      Object.defineProperty(picker, 'files', { value: stagedFiles });
      picker.dispatchEvent(new Event('change', { bubbles: true }));
    });
    expect(catalog).not.toHaveBeenCalled();
    await click('.attachment-menu > summary');
    await click('.chat-composer button[aria-label="存入文件库…"]');
    if (scenario === '已有对话') {
      const menu = host.querySelector<HTMLDetailsElement>('.attachment-menu')!;
      const picker = menu.querySelector<HTMLDialogElement>('dialog')!;
      expect(picker.open).toBe(true);
      const escape = new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true });
      const choice = picker.querySelector<HTMLButtonElement>('.knowledge-space-list button')!;
      await act(async () => choice.dispatchEvent(escape));
      expect(escape.defaultPrevented).toBe(false);
      expect(menu.open).toBe(true);
      await act(async () => choice.click());
    }
    const panel = host.querySelector<HTMLDialogElement>('#upload-activity-panel')!;
    expect(panel.open).toBe(true);
    expect(panel.querySelector('textarea')?.value).toBe(text);
    if (existing || replacing) expect(panel.textContent).toContain('报告.pdf');
    if (!existing || replacing) await act(async () => {
      const file = panel.querySelector<HTMLInputElement>('input[type=file]')!;
      Object.defineProperty(file, 'files', { value: [new File(['另选正文'], '报告.pdf', { type: 'application/pdf' })] });
      file.dispatchEvent(new Event('change', { bubbles: true }));
    });
    await click('#upload-activity-panel button[type=submit]');
    expect(question).not.toHaveBeenCalled(); expect(create).not.toHaveBeenCalled();
    if (switchAway) {
      await click('#upload-activity-panel [aria-label="关闭上传面板"]');
      await act(async () => { window.location.hash = '#/chat'; window.dispatchEvent(new HashChangeEvent('hashchange')); });
      await typeQuestion('另一段对话的草稿');
    }
    await act(async () => acknowledge({ ...upload, state: 'queued', content_digest: 'sha256:' + 'a'.repeat(64) }));
    expect(upload.space_ref).toBe(space.space_ref);
    expect(question).toHaveBeenCalledOnce();
    expect(question.mock.calls[0].slice(0, 4)).toEqual([id, text, expect.any(String),
      { target: 'one', operation_refs: [upload.operation_ref] }]);
    expect(question.mock.calls[0][5]?.interaction).toEqual({ kind: 'new_task',
      expected_control_version: existing ? 'upload-seen' : 'empty' });
    expect(create).toHaveBeenCalledTimes(existing ? 0 : 1);
    expect(send).not.toHaveBeenCalled();
    if (switchAway) await click('button[aria-controls="upload-activity-panel"]');
    expect(panel.textContent).toContain('文件和问题已保存，可以关闭页面');
    expect(input.value).toBe(switchAway ? '另一段对话的草稿' : '');
    expect(window.location.hash).toBe(replacing ? initialRoute : switchAway ? '#/chat' : '#/chat?conversation_id=' + id);
    if (replacing) {
      expect(host.querySelectorAll('[aria-label="待发送附件"] > li')).toHaveLength(stagedFiles.length);
      if (existing) {
        const uploadRemaining = vi.spyOn(client, 'uploadAttachment').mockResolvedValueOnce('original-A').mockResolvedValueOnce('original-B');
        await click('#upload-activity-panel [aria-label="关闭上传面板"]');
        await click('.send-button');
        expect(uploadRemaining).toHaveBeenCalledTimes(stagedFiles.length);
        for (const [index, file] of stagedFiles.entries()) expect(uploadRemaining.mock.calls[index][1]).toBe(file);
        expect(send.mock.calls[0].at(-1)).toEqual(['original-A', 'original-B']);
      }
    } else if (!switchAway) expect(host.querySelector('[aria-label="待发送附件"]')).toBeNull();
  } finally { await act(async () => root.unmount()); }
});

it('空白页选择的资料在首次创建和消息提交之间保持同一范围', async () => {
  const { client, host, root, render, click, send } = setupWorkbench();
  let created!: (value: Awaited<ReturnType<BusinessWorkbenchApiClient['createConversation']>>) => void;
  const create = vi.spyOn(client, 'createConversation').mockImplementation(() => new Promise(resolve => { created = resolve; }));
  try {
    await render(); await click('[data-testid="knowledge-choice"]');
    const input = host.querySelector('textarea')!;
    const question = '𠮷'.repeat(workbenchInputLimits.messageCharacters);
    const enter = (text: string) => act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(input, text);
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await enter(question + '？'); await click('.send-button');
    expect(create).not.toHaveBeenCalled(); expect(input.value).toBe(question + '？');
    await enter(question);
    await click('.send-button'); expect(create).toHaveBeenCalledOnce(); expect(send).not.toHaveBeenCalled();
    expect(host.querySelector<HTMLButtonElement>('[data-testid="knowledge-choice"]')?.disabled).toBe(true);
    await act(async () => created({ conversation_id: 'conversation-A', context_snapshot_ref: 'context', context_snapshot_hash: 'hash', audit_ref: 'audit' }));
    expect(send).toHaveBeenCalledWith('conversation-A', question, expect.any(String),
      { mode: 'auto', space_ref: 'space-A', source_refs: ['source-A'] }, { kind: 'new_task', expected_control_version: 'empty' }, undefined, undefined, { plugin_ids: [] });
    expect(window.location.hash).toBe('#/chat?conversation_id=conversation-A');
  } finally { await act(async () => root.unmount()); }
});

it('原消息确认未受理后改选资料，保留正文但必须使用新的请求身份', async () => {
  const { client, host, root, render, click, send } = setupWorkbench();
  vi.spyOn(client, 'createConversation').mockResolvedValue({ conversation_id: 'conversation-A',
    context_snapshot_ref: 'context', context_snapshot_hash: 'hash', audit_ref: 'audit' });
  vi.mocked(client.readConversation).mockResolvedValue({ conversation_id: 'conversation-A', context_snapshot_ref: 'context',
    context_snapshot_hash: 'hash', audit_ref: 'audit', message_limit: 100, messages_has_more: false,
    next_before_message_id: null, messages: [], submission: { status: 'failed', accepted_at: '2026-10-11T00:00:00Z',
      user_message_id: null, assistant_message_id: null } });
  send.mockRejectedValueOnce(new Error('提交未受理'));
  try {
    await render();
    await act(async () => {
      const input = host.querySelector('textarea')!;
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(input, '按新范围核对资料');
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await click('.send-button'); await click('[data-testid="knowledge-choice"]'); await click('.send-button');
    expect(send.mock.calls[1][1]).toBe('按新范围核对资料');
    expect(send.mock.calls[1][3]).toEqual({ mode: 'auto', space_ref: 'space-A', source_refs: ['source-A'] });
    expect(send.mock.calls[1][2]).not.toBe(send.mock.calls[0][2]);
  } finally { await act(async () => root.unmount()); }
});

it('文件库用于对话在同空间追加并去重，另一空间重新建立选择且仍遵守 50 份上限', async () => {
  const { host, root, render, click, library, chat, choice } = setupWorkbench();
  try {
    await render(); expect(choice()).toEqual({ mode: 'auto' }); await click('[data-testid="knowledge-choice"]');
    await library(); await click('[data-testid="append-document"]');
    expect(choice().source_refs).toEqual(['source-A', 'source-C']);
    await library(); await click('[data-testid="append-document"]');
    expect(choice().source_refs).toEqual(['source-A', 'source-C']);
    await click('[data-testid="maximum-selection"]'); await library(); await click('[data-testid="append-document"]');
    expect(host.textContent).toContain('每次最多选择 50 份文档'); await chat(); expect(choice().source_refs).toHaveLength(50);
    await library();
    await click('[data-testid="replace-document"]');
    expect(choice()).toEqual({ mode: 'auto', space_ref: 'space-B', source_refs: ['source-B'] });
  } finally { await act(async () => root.unmount()); }
});

it('资料失效后阻止新提交的按钮与键盘路径', async () => {
  const { host, root, render, click, send } = setupWorkbench();
  try {
    await render(); await click('[data-testid="checking-knowledge"]');
    expect(host.querySelector('.composer-issue')?.textContent).toBe('正在核对所选资料…');
    await click('[data-testid="expired-knowledge"]');
    const input = host.querySelector<HTMLTextAreaElement>('textarea')!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(input, '查询过期资料');
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
    expect(host.querySelector<HTMLButtonElement>('.send-button')?.disabled).toBe(true);
    expect(host.querySelector('.composer-issue')?.textContent).toContain('所选资料已过期或当前状态无法核对');
    const target = host.querySelector('.composer-issue button')?.getAttribute('popovertarget');
    expect(target).toBe(host.querySelector('.composer-tools[aria-label="选择知识库"]')?.id);
    await act(async () => input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true })));
    expect(host.querySelector('.chat-domain > .error-banner')).toBeNull();
    expect(send).not.toHaveBeenCalled();
    expect(host.textContent).toContain('所选资料已过期或当前状态无法核对');
  } finally { await act(async () => root.unmount()); }
});

it('切换会话后不把上一会话所选文件用于新消息', async () => {
  window.history.replaceState(null, '', '#/chat?conversation_id=conversation-A');
  const { client, host, root, render, send, library, chat } = setupWorkbench();
  vi.mocked(client.listConversations).mockResolvedValue({
    has_more: false, limit: 50,
    conversations: [
      { conversation_id: 'conversation-A', title: '会话甲', last_message_preview: '会话甲', message_count: 0 },
      { conversation_id: 'conversation-B', title: '会话乙', last_message_preview: '会话乙', message_count: 0 }
    ]
  });
  const read = vi.mocked(client.readConversation).mockImplementation(async (id, _before, key) => ({
    conversation_id: id, context_snapshot_ref: 'context', context_snapshot_hash: 'hash', audit_ref: 'audit',
    message_limit: 100, messages_has_more: false, next_before_message_id: null, messages: [],
    submission: key ? { status: 'completed', user_message_id: 'user-B', assistant_message_id: 'reply-B',
      accepted_at: '2026-10-10T00:00:02Z' } : null
  } satisfies ConversationDetail));
  send.mockResolvedValue({
    conversation_id: 'conversation-B', message_id: 'reply-B', finish_reason: 'completed'
  });
  try {
    await render();
    const choice = () => host.querySelector<HTMLButtonElement>('[data-testid="knowledge-choice"]')!;
    await act(async () => choice().click());
    expect(choice().textContent).toContain('source-A');
    expect(host.querySelector('.composer-scope')?.textContent).toContain('指定文档 1 份');
    await act(async () => {
      const draft = host.querySelector<HTMLTextAreaElement>('textarea')!;
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(draft, '会话甲的草稿');
      draft.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await library();
    const workspaceNavigation = host.querySelector<HTMLElement>('nav[aria-label="主要功能"]')!;
    expect(workspaceNavigation.querySelector('[aria-current="location"]')?.textContent).toBe('知识库');
    await act(async () => host.querySelector<HTMLButtonElement>('[data-testid="open-document"]')!.click());
    expect(window.location.hash).toBe('#/materials?space_ref=space-B&page=document&source_ref=source-B&section=versions');
    await act(async () => host.querySelector<HTMLButtonElement>('[data-testid="browse-other-space"]')!.click());
    await chat();
    expect(choice().textContent).toContain('source-A');
    await library();
    expect(host.querySelector('[data-testid="browse-other-space"]')?.textContent).toContain('space-B');
    await chat();
    await act(async () => {
      const next = [...host.querySelectorAll<HTMLButtonElement>('.conversation-item')]
        .find(item => item.textContent?.includes('会话乙'))!;
      next.click();
    });
    expect(choice().textContent).toBe('{"mode":"auto"}');
    expect(host.querySelector('.conversation-row.active strong')?.textContent).toBe('会话乙');
    expect(read.mock.calls.some(([id]) => id === 'conversation-B')).toBe(true);
    expect(host.querySelector<HTMLTextAreaElement>('textarea')?.value).toBe('');
    const input = host.querySelector<HTMLTextAreaElement>('textarea')!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(input, '查询当前会话');
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await act(async () => host.querySelector<HTMLButtonElement>('.send-button')!.click());
    expect(send).toHaveBeenCalledWith('conversation-B', '查询当前会话', expect.any(String),
      { mode: 'auto' }, { kind: 'new_task' }, undefined, undefined, { plugin_ids: [] });
    await act(async () => {
      [...host.querySelectorAll<HTMLButtonElement>('.conversation-item')]
        .find(item => item.textContent?.includes('会话甲'))!.click();
    });
    expect(host.querySelector<HTMLTextAreaElement>('textarea')?.value).toBe('会话甲的草稿');
    expect(JSON.parse(choice().textContent!)).toEqual({ mode: 'auto', space_ref: 'space-A', source_refs: ['source-A'] });
    expect(host.querySelector<HTMLButtonElement>('.send-button')?.disabled).toBe(true);
    await act(async () => host.querySelector<HTMLButtonElement>('[data-testid="verified-knowledge"]')!.click());
    await act(async () => host.querySelector<HTMLButtonElement>('.send-button')!.click());
    expect(send.mock.calls.at(-1)?.[3]).toEqual({ mode: 'auto', space_ref: 'space-A', source_refs: ['source-A'] });
  } finally {
    await act(async () => root.unmount());
  }
});
