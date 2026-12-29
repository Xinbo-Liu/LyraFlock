# M11 文件、预览和下载

同一份文件可以随消息发送、导入团队知识库，或提交给图像识别服务。排查文件访问问题时，先确认由哪个功能接收了文件，再分别检查原文件、暂存文件、预览和下载的访问权限，以及由谁负责清理。文件已保存，并不意味着智能体已经获准读取。

[模块导航](../README.md#核心模块) · [附件表](../database_design/conversations.md) · [上传交接](../database_design/files_and_ocr.md) · [保留和删除](../governance/data_lifecycle.md)

<a id="先区分文件身份"></a>

## 先确认要访问的是哪一份文件

| 用户持有的标识     | 读取前要核对的范围                       | 内容从哪里来                   |
|--------------------|------------------------------------------|--------------------------------|
| 会话附件           | 账号、会话、附件引用和状态               | 会话附件元数据与有序分块       |
| 知识上传引用       | 提交账号、空间和接收或发布租约           | 暂存对象和导入清单             |
| 来源版本和原件引用 | 组织、空间、资料版本、原件和当前访问权   | 知识目录定位的受控原件         |
| OCR 批次和尝试     | 提交账号、原分区、批次、图片与尝试       | OCR 单图和规范结果表           |
| 任务输出引用       | 责任主体、任务、轮次、指定输出及其原文档 | 已发布的轮次输出或受权原始输出 |

文件名只用于显示和在授权范围内查找文件。客户端不能提交宿主机路径，也不能根据 URL 拼接存储地址。即使两个文件同名，通过不同功能上传的文件也各有自己的访问权限。

## 从字节到可引用内容

[会话附件](../../src/app/application/conversation/attachments.py)先登记 `POST /conversations/{conversation_id}/attachments`，再对返回引用的 `/content` 发送内容。读取时限制声明长度和实际流入字节，检查摘要与适用的文件格式。较大的载荷经过临时文件处理，持久端按顺序保存分块。发送前的已上传状态与消息已采用的状态分开。读取和下载必须再次核对归属。

[知识上传](../../src/business_workbench/upload_routes.py)先为目标空间登记，再向 `PUT /knowledge/uploads/{upload_ref}/content` 写入内容。`submit` 通过[交接协调器](../../src/business_workbench/upload_handoff.py)检查原操作和当前授权。暂存、受理、解析完成和资料可查询有各自的记录。请求断开时优先对账 `operation_ref`、清单摘要和当前空间。不要重复创建导入操作来掩盖原状态。

## 预览、下载与权限变化

[内容访问](../../src/business_workbench/content_access.py)与[预览](../../src/business_workbench/preview.py)将访问检查、文件目录、指定材料切片和原件读取区分开。打开脚注使用准确的来源版本和定位信息。列表允许展示文件名，并不能保证随后仍可打开原件。前端可以先询问 `/access`，最终请求仍要通过服务器校验。读取受限时保留清晰的错误，不能改读其他版本或直接打开本机目录。

任务输出按 `/tasks/{task_ref}/rounds/{round_number}/outputs/{output_ref}/download` 定位。[TaskService.read_output](../../src/app/application/tasks/service.py)检查当前任务和指定轮次，仅解析所选输出需要的原文档关系。若结果是 `DocumentReference`，还要追溯可读原始文档。[导出](../../src/app/application/tasks/exports.py)只处理通过校验的内容。文件已生成、已允许下载、浏览器实际保存分别需要不同证据。

## 写入中断和清理

- **接收时中断**　先读上传状态和原租约。过期接收可以按[接收维护](../../src/business_workbench/uploads.py)释放。治理清理有独立的修订和隔离控制，不能靠等待过期跳过。
- **发布后断线**　按原操作与清单确认控制面是否已经接受。身份或修订变化时重新核权，材料或摘要不匹配时停止交接。
- **删除时仍有读者**　先阻止访问和迟到写回，再处理后台清理与物理回收。受控根内的临时文件清理、用户资料的删除义务和备份保留有不同依据。见[文件安全](../../src/app/infrastructure/storage/file_safety.py)与[存储治理](../../src/app/infrastructure/storage/README.md)。

**核对依据**　[接收租约](../../tests/integration/business_workbench/test_upload_receiving.py)、[已接受请求重传](../../tests/unit/business_workbench/test_upload_accepted_replay_access.py)、[预览](../../tests/unit/business_workbench/test_preview.py)、[选定来源权限](../../tests/integration/tasks/test_selected_source_authorization.py)。新增格式要沿上传、解析、可见性、原文定位、导出和回收逐段确认，不扩大文件访问范围。
