/** 工作区身份、显示名称与会话地址的共享声明；功能模块和应用壳使用同一内部地址边界。 */
export const workspaceTitles = {
  'internal-tools': '内部工具', 'business-tools': '业务工具', 'mcp-tools': 'MCP 外部工具',
  agents: '智能体', chat: '聊天', ocr: '图片 OCR', materials: '资料使用', tasks: '任务', admin: '知识管理', evaluation: '问答质量检查', processing: '处理中心', diagnostics: '系统日志', preview: '资料预览', recycle: '回收站', accounts: '账号管理', models: '模型目录'
} as const;
export type Workspace = keyof typeof workspaceTitles;

export function conversationHref(conversationId?: string): string {
  return `#/chat${conversationId ? `?${new URLSearchParams({ conversation_id: conversationId })}` : ''}`;
}

export function previewReturnRoute(hash: string): string | undefined {
  const match = /^#\/([^?]+)(?:\?.*)?$/.exec(hash);
  return match && match[1] !== 'preview' && Object.hasOwn(workspaceTitles, match[1]) ? hash : undefined;
}

/** 未保存页面暂存离开动作；确认后执行原导航，不再次触发拦截。 */
export type NavigationGuard = (proceed: () => void) => void;
