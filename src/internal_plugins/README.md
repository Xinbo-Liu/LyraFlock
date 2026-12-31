# 内部插件

内部插件负责实现工具协议并连接所需资源。宿主通过插件管理器启动和停止插件、管理租约，并在关闭前等待运行中的请求结束。对话、任务调度和账号由宿主中相应的业务模块处理。应用服务保存实例配置、配置版本和执行快照。

`ocr` 定义专用 OCR 引擎和视觉语言模型的部署方式，分别管理所需参数，并负责受控传输和解析返回结果。
视觉适配器沿用模型网关的协议和物理资源标识，与网关共用容量限制。它不读取聊天参数，也不会创建聊天任务。
模型策略、能力及执行选择声明在 `ocr.models`；文字、表格和原始输出使用中立 OCR 结果合同。

时间校准、计算器、自然日期和知识库使用各自的调用入口，目录直接展示这些能力。用户目录和模型工具目录分别生成。批量图片 OCR 只由用户操作触发。

详细行为见 [OCR 说明](../../docs/plugins/ocr/README.md) 和 [插件架构](../../docs/plugins/README.md)。

<!-- BEGIN GENERATED: scripts.docs.sync_repository_responsibilities -->
<!-- GENERATED BODY: repository-responsibilities/v2; DO NOT EDIT -->
> 目录与职责取自当前仓库文件，链接指向对应实现或说明。

<details>
<summary>展开目录与文件职责</summary>

- **[lyra\_web/](lyra_web)**
  - [\_\_init\_\_.py](lyra_web/__init__.py) — 公开网页检索。仅通过受控搜索服务取得正文，不连接返回的网址。
  - [provider.py](lyra_web/provider.py) — 官方公开网页检索。只接收宿主冻结的短词和单批回调，绝不访问搜索结果中的页面。
  - [results.py](lyra_web/results.py) — 从搜索结果筛选可采用的网页快照。只保存正文、来源和有限候选，不把摘要伪装成原文。
- **[ocr/](ocr)**
  - [\_\_init\_\_.py](ocr/__init__.py) — 图片 OCR 专项：单图引擎适配和结果规范化，不持有宿主状态。
  - [configuration.py](ocr/configuration.py) — OCR 部署绑定只描述服务、部署身份与资源上限；用户策略由实例保存。
  - [engine.py](ocr/engine.py) — 单图引擎端口及 Unlimited-OCR-2 受控 HTTP 适配器；引擎变化不泄露给宿主。
  - [models.py](ocr/models.py) — OCR 模型策略、能力与执行选择；独立于聊天生成参数和部署凭证。
  - [parser.py](ocr/parser.py) — 解析 Unlimited-OCR-2 原生块标记和表格；异常结构降级，不猜测缺失内容。
  - [provider.py](ocr/provider.py) — 仅宿主可调用的多模型 OCR 插件；策略、模型部署和图片执行分别持有。
  - [vision.py](ocr/vision.py) — 按单图请求执行文字识别或视觉问答，返回可核对的区域与属性。任务和历史由调用方管理。
- [\_\_init\_\_.py](__init__.py) — 用户内部工具的运行实现；不承载业务识别协议或宿主账户存储。

</details>
<!-- END GENERATED: scripts.docs.sync_repository_responsibilities -->
