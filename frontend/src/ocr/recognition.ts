/** 识别内容和思考开关只取自部署或执行时封存的能力。 */
import type { components } from '../api/schema.generated';

type Features = components['schemas']['RecognitionCapabilities'];
export type RecognitionTask = 'auto' | 'text' | 'table';

export function supportsThinking(features?: Features | null) {
  return (features?.template_profile ?? 'standard') !== 'standard';
}

export function recognitionLabels(features?: Features | null) {
  if (!features) return '缺少能力声明';
  return [features.text && '文字', features.table && '表格', features.visual_question && '图片问答']
    .filter(Boolean).join('、');
}

export function batchRecognition(model: components['schemas']['OcrModelIdentity']) {
  return model.capabilities.text || model.capabilities.table;
}
