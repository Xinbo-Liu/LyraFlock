# M08 模型能力、调用与容量

任务失败时，先找出它实际调用的模型，再查当时启用了哪些功能。文本生成、工具调用和自动规划各有不同的条件。切换默认模型不会改变已有任务保存的配置。下文按协议、模型能力、配置快照和共享容量介绍排查方法。

[模块导航](../README.md#核心模块) · [模型配置](../governance/model_configuration.md) · [执行端口与诊断](../../src/model_gateway/README.md) · [模型快照示例](../database_design/json_contracts.md#模型配置快照)

用户选中的是一个已登记的模型和可用策略。任务受理时固定本次调用依据，执行时网关解析提供方协议、管理并发和流式响应。判断兼容性要看具体模板、工具往返、上下文、输出结构和配套资源。目录里能够列出模型只说明完成了其中一步。

## 先确定要改哪一层

| 目标                       | 对应入口                                                                                                               | 生效范围                                     |
|----------------------------|------------------------------------------------------------------------------------------------------------------------|----------------------------------------------|
| 在已有服务上登记其他权重   | [部署绑定与登记](../../src/app/infrastructure/model_registration.py)                                                   | 服务允许的模型名、用途、模板与能力           |
| 调整默认模型或受支持的档位 | [管理操作](../governance/model_configuration.md#管理与选择)和[持久记录](../database_design/tasks.md)                   | 受理时读取的默认值和策略修订                 |
| 增加一种服务协议           | [提供方合同](../../src/model_gateway/providers/contracts.py)与[注册清单](../../src/model_gateway/providers/catalog.py) | 输入编译、传输、流解析、错误、资源及就绪检查 |
| 处理视觉批次或向量         | [图片识别](ocr.md)与[向量存储](../database_design/vector_storage.md)                                                   | 各自的输入、限额、模型策略和验收条件         |

`models.json` 记录服务、容量、模型和凭据引用。只有在启动时才会读取受控凭据。`model_ref` 按服务协议和模型名称标识模型，`model_config_ref` 标识实际生效的配置，`resource_ref` 则对应物理服务。多个地址指向同一服务时，部署配置应明确让它们共用容量标识。再注册一个适配器不会增加服务器能同时处理的请求数。

### 两种已有协议的分界

- [vLLM](../../src/model_gateway/providers/vllm.py)使用 Chat SSE。[协议编译](../../src/model_gateway/providers/vllm_protocol.py)与分词预检要使用一致的模板、历史和工具。服务窗口、输入及输出预留必须匹配。支持的推理档位由声明的模板能力决定，调整档位时将生成参数和修订一起绑定。
- [Ollama](../../src/model_gateway/providers/ollama.py)使用原生 NDJSON。模型绑定采用部署的静态参数，任务不带动态档位和修订。预检和发送复用请求编译结果。两种流都需要完整终态和合法的工具参数，不能把半段 JSON 当作工具调用。
- `tools` 与 `structured_output` 分别声明，未声明时关闭。带工具的请求需要前者，要求响应结构的请求需要后者。[能力检查](../../src/model_gateway/providers/contracts.py)拒绝未声明的组合。没有结构化输出能力时应检查当前功能是否有可用的原生工具路径，不能把全部模型预先限定在某个厂商或固定模板上。
- 视觉模型、专用 OCR 和知识嵌入各有独立合同。聊天能回复不证明可以识图、生成可用向量或执行工具。配置例子中的设备、模型名和启动选项只适用于对应组合。

## 一次模型轮次怎样完成

1. [准备器](../../src/model_gateway/providers/planning.py)校验提供方、配置、网络边界与探针，生成只读计划。[运行装配](../../src/model_gateway/runtime.py)负责启动和关闭。纯配置编译不能打开连接，生成档位也不能暗换服务。
2. 任务受理事务读取本实例的默认选择和对应策略，显式选择仍需验证适用性。排队、补答和恢复沿用原绑定。若把新模型切为默认，旧任务仍需要原服务与配置可用。不得以重试为由重新抽取当前默认值。
3. [原生网关](../../src/model_gateway/native.py)校验中立输入及具体协议包装。调用身份覆盖历史、私有续接状态、工具定义和配置。在[容量许可](../../src/model_gateway/admission.py)内登记请求摘要与派发身份，再调用提供方。工具执行、等待用户或子任务不应占用同一次生成的槽位。
4. [vLLM 流](../../src/model_gateway/providers/vllm_stream.py)和 [Ollama 流](../../src/model_gateway/providers/ollama_stream.py)分别还原完整轮次。普通正文进入已绑定的接收端，推理和工具参数保留在私有路径。模型返回工具请求后交给[执行引擎](task_execution.md)继续。模型提供方不能批准调用，也不能裁定答案是否可以交付。
5. 提供方实际报告的用量归入原步骤。未报告的部分保持未知。返回、取消或关闭时若还有提供方子任务，许可随其实际退出释放。停止服务先关准入，再关闭客户端并检查迟到清理。

## 从现象定位失败

- **能登录但无法发起任务**　对照模型目录中的工具声明、活动服务、候选档位、任务原绑定和[就绪检查](operations.md)。恢复模型服务后先看原任务状态，不重复提交同一输入。
- **提示容量不足**　检查中立输入、模板开销、工具历史、服务分词和输出预算。`ModelInputTooLarge` 可能来自本地编译或提供方容量反馈，`ModelInputPrecheckFailed` 表示预检无法确认。两者处理依据不同。
- **首字慢**　依次查看任务排队、`admission_wait`、提供方预检、首个生成事件、首个普通正文、安全发布和浏览器消费。私有推理或工具片段也会使 `first_generation` 成立。不能把这个时间当成用户已经看到回复的时刻。
- **中途断流**　区分未派发、派发后不可用、空响应和结构损坏。对照派发登记、终态和原步骤回执。由任务层决定是否允许恢复。网关不补造工具调用，也不能通过删除文本标记来猜测输出边界。

支持新协议时，从[注册项与工厂](../../src/model_gateway/providers/contracts.py)、[受管包装器](../../src/model_gateway/providers/runtime_wrapper.py)和[部署入口](../governance/model_configuration.md#声明模型能力)逐层检查。回归依据包括[准备阶段](../../tests/unit/model_gateway/test_provider_planning.py)、[原生工具](../../tests/unit/model_gateway/test_native_tools.py)、[协议边界](../../tests/unit/model_gateway/test_gateway_contracts.py)、[并发许可](../../tests/unit/model_gateway/test_resource_admission.py)与[配置修订](../../tests/integration/tasks/test_model_configuration_revisions.py)。真实服务兼容结论只适用于有运行证据的组合。
