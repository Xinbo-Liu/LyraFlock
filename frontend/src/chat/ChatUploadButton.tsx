/** 从当前对话选择有上传权限的空间，文件交给共用上传面板。 */
import { useState } from 'react';
import type { BusinessWorkbenchApiClient, CatalogPage } from '../api/client';
import { useUploadCommands } from '../knowledge/KnowledgeActivity';
import { KnowledgeSpacePicker } from '../knowledge/KnowledgeSpacePicker';
import { canUploadToSpace, failure } from '../knowledge/knowledgeViews';
import { useKnowledgeRequests } from '../knowledge/useKnowledgeRequests';
import type { UploadConversation } from '../knowledge/uploadActivity';

const empty: CatalogPage<'spaces'> = { view: 'spaces', items: [], next_after_ref: null };

export function ChatUploadButton({ client, conversation, question, spaceRef, disabled, attachment, files }: {
  client: BusinessWorkbenchApiClient; conversation: UploadConversation; question?: string; spaceRef?: string; disabled: boolean;
  attachment?: { attachment_ref: string; filename: string };
  files?: File[];
}) {
  const uploads = useUploadCommands();
  const requests = useKnowledgeRequests(client, conversation.id ?? '');
  const [spaces, setSpaces] = useState(empty), [after, setAfter] = useState<string>();
  const [loading, setLoading] = useState(false), [error, setError] = useState('');
  async function load(cursor?: string) {
    const request = requests.begin('spaces');
    setLoading(true); setError(''); setAfter(cursor); setSpaces(empty);
    try {
      const page = await client.catalog('spaces', { after_ref: cursor }, request.signal);
      if (!request.current()) return;
      const platformAdmin = client.sessionIdentity?.role === 'platform_admin';
      setSpaces({ ...page, items: page.items.filter(space => space.state === 'active' && !space.pending_access_revision
        && canUploadToSpace(space, platformAdmin)) });
    } catch (reason) {
      if (request.current()) setError(failure(reason));
    } finally { if (request.current()) setLoading(false); }
  }
  async function select(ref: string) {
    const space = spaces.items.find(item => item.space_ref === ref);
    if (!space || disabled) return;
    if (!attachment || !conversation.id) {
      uploads.start(space, null, question === undefined ? undefined : { question, conversation }, files);
      return;
    }
    const request = requests.begin('original');
    setLoading(true); setError('');
    try {
      const metadata = await client.attachmentMetadata(conversation.id, attachment.attachment_ref, request.signal);
      if (!request.current()) return;
      const file = await client.attachmentFile(conversation.id, attachment.attachment_ref, metadata, request.signal);
      if (request.current()) uploads.start(space, null, undefined, file);
    } catch (reason) {
      if (request.current()) setError(failure(reason));
    } finally { if (request.current()) setLoading(false); }
  }
  return <>
    <KnowledgeSpacePicker actionLabel="存入文件库…" selectOnlySpace spaceRef={spaceRef ?? ''}
      spaces={spaces} after={after} load={load} error={error} loading={loading} disabled={disabled} onSelect={ref => void select(ref)} />
    {attachment && error && <span role="alert">{error}</span>}
  </>;
}
