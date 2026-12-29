/** 批次和尝试共用实际执行摘要，历史展示不读取当前默认配置。 */
import { recognitionLabels, supportsThinking } from './recognition';
import { Icon } from '../shared/Icon';
import type { OcrSelection } from '../api/client';

export function OcrSelectionSummary({ selection }: { selection: OcrSelection }) {
  return <div className="ocr-selection-summary"><p>{selection.model.title} · {supportsThinking(selection.model.capabilities)
    ? `思考${selection.mode === 'on' ? '开启' : '关闭'} · ` : ''}{selection.configuration_revision === null
      ? '未登记实例配置修订' : `配置修订 ${selection.configuration_revision}`}</p>
    <details className="quiet-disclosure"><summary>执行参数与模型身份<Icon name="expand" /></summary>
      <dl className="metadata-list"><dt>模型</dt><dd>{selection.model.model_id}</dd>
        <dt>模型修订</dt><dd>{selection.model.model_revision}</dd>
        <dt>部署绑定</dt><dd>{selection.model.deployment_revision}</dd>
        <dt>运行修订</dt><dd>{selection.model.runtime_revision}</dd>
        <dt>预处理</dt><dd>{selection.model.preprocessing_revision}</dd>
        <dt>调用预算</dt><dd>{selection.parameters.timeout_seconds} 秒</dd>
        <dt>识别内容</dt><dd>{selection.recognition === 'text' ? '仅文字' : selection.recognition === 'table' ? '仅表格' :
          recognitionLabels(selection.model.capabilities).replace('、图片问答', '')}</dd>
        {selection.parameters.adapter === 'vision_chat' ? <><dt>结构化输出</dt><dd>{selection.model.capabilities.structured_output ? '已启用' : '未启用'}</dd>
          <dt>输出预算</dt><dd>{selection.parameters.max_output_tokens} Token</dd>
          <dt>采样温度 / top_p</dt><dd>{selection.parameters.temperature} / {selection.parameters.top_p}</dd></>
          : <><dt>裁剪上限</dt><dd>{selection.parameters.max_crops}</dd><dt>输出预算</dt><dd>{selection.parameters.max_new_tokens} Token</dd></>}
      </dl>
    </details>
  </div>;
}
