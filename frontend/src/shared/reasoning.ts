/** 统一展示模型的思考档位，保留接口中的模式标识和能力限制。 */
import type { ModelGeneration } from '../api/client';

export const reasoningLabels = {
  off: '关闭', low: '轻量', medium: '中等', xhigh: '深入'
} satisfies Record<ModelGeneration['mode'], string>;
