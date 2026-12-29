# 上传交接与图片识别数据

文件上传后由谁保管？识别失败后能重试哪张图片？下面分别从上传租约、规范包、识别批次、单张图片和每次尝试的记录中查找答案，并说明何时可以回收文件。

[数据域](overview.md) · [文件访问](../module_design/storage.md) · [OCR 执行](../module_design/ocr.md)

## ER-10 上传与知识导入

```mermaid
flowchart TB
    A["wb_identity.account"] -.->|所属账号| U["wb_upload.upload"]
    M["upload_maintenance"] -->|active_operation_ref| C["upload_cleanup"]
    C -.->|清理范围与目标清单| U
    U ==>|受控目录、清单与内容摘要| P["规范包"]
    P ==>|导入| K["kb_catalog.import_package"]
    U ==>|操作号和请求摘要| O["kb_control.operation"]
    B["wb_identity.operation_origin"] ==>|原主体| O
```

[UploadStore](../../src/business_workbench/uploads.py) 记录上传程序何时收到了文件、何时把文件交给下一环节。暂存目录中的完整文件只说明现在有内容可供检查。要确认目标空间是否允许接收、资料是否已构建或发布，请查看[知识目录](knowledge.md)。

- [`upload`](../database_descriptions/workbench_uploads.md#upload) 保存上传引用、唯一操作号、账号和空间、请求与对象引用、大小、接收租约、清单以及发布租约。`begin_receive` 抢占接收权，`finish_receive` 在重新核验租约后登记摘要和清单。失败释放或回收过期接收者。账号与空间索引服务列表，到期索引用于清理。分析中资料另由状态和对象引用筛选。
- [交接协调器](../../src/business_workbench/upload_handoff.py)先按账号和空间查原受理结果，按发布租约准备包，再核对清单摘要、账号与组织。批量路径先绑定原主体再入队，直接路径核对受理回执后补写本地标记。相同操作重放也要核权。`accepted` 不能用来断定已启用知识版本。
- [`upload_cleanup`](../database_descriptions/workbench_uploads.md#upload_cleanup) 按治理操作锁定空间、清理范围、目标和清单摘要。`preparing` 到 `logical_complete` 的进展必须与同一清理修订一致。空间索引便于定位受影响操作。[`upload_maintenance`](../database_descriptions/workbench_uploads.md#upload_maintenance) 记录当前操作、修订与隔离代次。独立维护器按[清理实现](../../src/business_workbench/upload_maintenance.py)复核，不因墙钟超时自行解除未决清理。

## ER-11 OCR 的批次、单图和尝试

```mermaid
flowchart TB
    I["image"] -->|batch_ref| B["batch"]
    C["image_content"] -->|image_ref| I
    T["attempt"] -->|image_ref| I
    R["result"] -->|attempt_ref| T
    I -.->|latest_attempt_ref| T
    Q["quota"] -.->|账号与实例记账| B
    W["consumer"] -.->|租约下领取和提交| T
    B -.->|账号与分区| A["wb_identity.account"]
```

[OCR 存储](../../src/business_workbench/ocr/store.py)在 `wb_ocr` 内用短写事务管理额度、进度和结果。批次、图片、尝试之间的实线均有级联删除。最新尝试指针与额度使用应用约束。

- [`batch`](../database_descriptions/workbench_ocr.md#batch) 按批次标识读取，账号、分区和请求号唯一。请求摘要防止同键换内容。保存原操作者、绑定与选项快照。所有者索引服务历史页，回收索引用于到期处理。提交、取消和软删除分开记录。
- [`image`](../database_descriptions/workbench_ocr.md#image) 的批次内位置唯一。登记文件名、尺寸、摘要、可读状态和最新尝试，单图损坏可标为 `failed`。[`image_content`](../database_descriptions/workbench_ocr.md#image_content) 一图一行，持有授权读取的二进制内容，批次列表不需要加载原图。
- [`attempt`](../database_descriptions/workbench_ocr.md#attempt) 每次识别追加独立行，记录入队、开始、完成、状态、失败原因和额度。按图索引追溯历史，队列索引支持领取，部分唯一索引阻止同图同时有多个活动尝试。普通重试沿用原快照，重新识别明确选择新快照。
- [`result`](../database_descriptions/workbench_ocr.md#result) 以尝试标识保存成功或降级的规范结果。读取或导出按批次、图及尝试共同核权。原始响应不得直接进入摘要页或诊断。
- [`quota`](../database_descriptions/workbench_ocr.md#quota) 按账号及实例容量记账。图片、结果和在途预留在同一写入边界内检查。取消释放未完成尝试的结果预留，仍保存的历史和回收站载荷继续计入额度。
- [`consumer`](../database_descriptions/workbench_ocr.md#consumer) 是单消费者租约。取得、续期、领取和完成核对持有者与有效期，失效执行者不得采用结果。模型调用不持有长数据库写事务。软删除停止执行，恢复不主动发起推理。过期清理按批处理并核对删除账本。

**追踪依据**　[上传交接](../../tests/integration/business_workbench/test_upload_handoff.py)、[清理隔离](../../tests/integration/business_workbench/test_upload_maintenance.py)和[识别存储](../../tests/integration/business_workbench/test_ocr_store.py)。
