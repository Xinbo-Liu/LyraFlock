<!-- GENERATED: scripts.docs.sync_database_descriptions; DO NOT EDIT -->

# PostgreSQL 图片 OCR对象说明

使用 `show --store workbench_ocr <完整身份>` 查询下列对象。连接实例的参数和权限见
[现场检查和同步](README.md#现场检查和同步)。

说明摘要：`sha256:1b2853cd7803b79738922c13f988760dbc2e4f824c6e63a2c7cdde7fd0584b46`。已登记对象：64。

展开表下的安装定义可查看字段类型、可空性、默认值、约束和索引。未限定名称使用本域命名空间。摘录仅用于查阅，不能单独执行。

## 命名空间

### `wb_ocr`

独立图片 OCR 历史域；原图和结果仅向原账号及授权分区开放，回收站计入额度。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)；[store.py](../../src/business_workbench/ocr/store.py)。

## 表

### `attempt`

不可覆盖的单图执行历史；重试创建新行，按所选重试方式固定绑定与识别参数，不改写原尝试。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)；[store.py](../../src/business_workbench/ocr/store.py)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE attempt (
        attempt_ref TEXT COLLATE "C" PRIMARY KEY,
        image_ref TEXT COLLATE "C" NOT NULL REFERENCES image(image_ref) ON DELETE CASCADE,
        state TEXT NOT NULL CHECK(state IN ('queued','running','succeeded','degraded','failed','cancelled')),
        binding_json TEXT NOT NULL,
        created_at BIGINT NOT NULL, started_at BIGINT, finished_at BIGINT,
        failure_code TEXT, result_bytes BIGINT NOT NULL CHECK(result_bytes>=0),
        reserved_bytes BIGINT NOT NULL CHECK(reserved_bytes>=0), selection_json TEXT NOT NULL
    );
CREATE INDEX attempt_image ON attempt(image_ref,attempt_ref);
CREATE INDEX attempt_queue ON attempt(attempt_ref) WHERE state='queued';
CREATE UNIQUE INDEX attempt_active_image ON attempt(image_ref) WHERE state IN ('queued','running');
```

</details>

### `batch`

账号在原授权分区内提交的图片批次；元数据与大载荷分离。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE batch (
        batch_ref TEXT COLLATE "C" PRIMARY KEY, request_ref TEXT COLLATE "C" NOT NULL,
        account_ref TEXT COLLATE "C" NOT NULL, partition_ref TEXT COLLATE "C" NOT NULL,
        request_digest TEXT COLLATE "C" NOT NULL, actor_json TEXT NOT NULL,
        created_at BIGINT NOT NULL, submitted_at BIGINT,
        cancelled BOOLEAN NOT NULL DEFAULT FALSE, deleted_at BIGINT, governance_digest TEXT,
        binding_json TEXT NOT NULL, selection_json TEXT NOT NULL,
        UNIQUE(account_ref,partition_ref,request_ref)
    );
CREATE INDEX batch_owner ON batch(account_ref,partition_ref,batch_ref);
CREATE INDEX batch_recycle ON batch(deleted_at) WHERE deleted_at IS NOT NULL;
```

</details>

### `consumer`

单消费者租约；只有当前有效持有者能领取任务或采用结果。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE consumer (
        singleton INTEGER PRIMARY KEY CHECK(singleton=1), owner_ref TEXT COLLATE "C",
        expires_at BIGINT NOT NULL DEFAULT 0
    );
```

</details>

### `image`

单图元数据和首次预留；正文只存在 image_content，不参与历史列表。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE image (
        image_ref TEXT COLLATE "C" PRIMARY KEY,
        batch_ref TEXT COLLATE "C" NOT NULL REFERENCES batch(batch_ref) ON DELETE CASCADE,
        position INTEGER NOT NULL CHECK(position>=0 AND position<20), filename TEXT NOT NULL,
        media_type TEXT NOT NULL CHECK(media_type IN ('image/png','image/jpeg')),
        size_bytes BIGINT NOT NULL CHECK(size_bytes>0 AND size_bytes<=10485760),
        width INTEGER, height INTEGER,
        state TEXT NOT NULL CHECK(state IN ('pending','ready','failed')), failure_code TEXT,
        source_bytes BIGINT NOT NULL CHECK(source_bytes>=0),
        result_reserve BIGINT NOT NULL CHECK(result_reserve>=0),
        content_digest TEXT COLLATE "C", latest_attempt_ref TEXT COLLATE "C",
        UNIQUE(batch_ref,position)
    );
```

</details>

### `image_content`

独立原图载荷表；按单图有界读取，不在历史列表加载。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE image_content (
        image_ref TEXT COLLATE "C" PRIMARY KEY REFERENCES image(image_ref) ON DELETE CASCADE,
        content BYTEA NOT NULL CHECK(octet_length(content)>0 AND octet_length(content)<=10485760)
    );
```

</details>

### `quota`

账号与实例容量账本；原图、结果和在途预留在同一事务计数。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE quota (
        account_ref TEXT COLLATE "C" PRIMARY KEY,
        used_bytes BIGINT NOT NULL CHECK(used_bytes>=0)
    );
```

</details>

### `result`

成功或降级尝试的完整规范 JSON 结果；原始模型输出仅通过授权读取。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE result (
        attempt_ref TEXT COLLATE "C" PRIMARY KEY REFERENCES attempt(attempt_ref) ON DELETE CASCADE,
        content BYTEA NOT NULL CHECK(octet_length(content)>0 AND octet_length(content)<=4194304)
    );
```

</details>

## 字段

### `attempt.attempt_ref`

服务端生成的 UUIDv7 尝试引用，也用于运行关联。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)；[store.py](../../src/business_workbench/ocr/store.py)。

### `attempt.binding_json`

该次执行尝试固定的完整插件贡献 JSON；首次执行沿用批次绑定，默认重试沿用原尝试，显式选择当前配置才重新解析。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)；[store.py](../../src/business_workbench/ocr/store.py)。

### `attempt.created_at`

尝试建立时的 UTC 微秒时间。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)；[store.py](../../src/business_workbench/ocr/store.py)。

### `attempt.failure_code`

固定失败原因；成功或降级结果的解析警告保存在结果合同中。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)；[store.py](../../src/business_workbench/ocr/store.py)。

### `attempt.finished_at`

终态提交时的 UTC 微秒时间。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)；[store.py](../../src/business_workbench/ocr/store.py)。

### `attempt.image_ref`

复用的已接受原图引用。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)；[store.py](../../src/business_workbench/ocr/store.py)。

### `attempt.reserved_bytes`

在途结果空间预留；终态原子替换为实际结果字节或释放。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)；[store.py](../../src/business_workbench/ocr/store.py)。

### `attempt.result_bytes`

已保存结果的实际 UTF-8 字节数。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)；[store.py](../../src/business_workbench/ocr/store.py)。

### `attempt.selection_json`

该次执行尝试固定的策略修订、模型身份、识别模式及完整参数；默认重试沿用原尝试，显式选择当前配置才重新解析，领取与恢复按保存值核验。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)；[store.py](../../src/business_workbench/ocr/store.py)；[storage_validation.py](../../src/business_workbench/ocr/storage_validation.py)；[models.py](../../src/internal_plugins/ocr/models.py)。

### `attempt.started_at`

消费者领取时的 UTC 微秒时间。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)；[store.py](../../src/business_workbench/ocr/store.py)。

### `attempt.state`

排队、运行、成功、降级、失败或取消的身份与授权状态。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)；[store.py](../../src/business_workbench/ocr/store.py)。

### `batch.account_ref`

批次的原提交账号。包括管理员在内的访问者均须满足账号归属条件。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)；[store.py](../../src/business_workbench/ocr/store.py)。

### `batch.actor_json`

固定提交主体、组织和权限上限；后台还必须回读当前账号权限。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)；[store.py](../../src/business_workbench/ocr/store.py)。

### `batch.batch_ref`

服务端生成的 UUIDv7 批次引用。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)；[store.py](../../src/business_workbench/ocr/store.py)。

### `batch.binding_json`

批次首次受理时固定的完整插件贡献 JSON，包含展示定义；同一请求重发沿用原值，首次提交识别据此创建各图的执行尝试。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)；[store.py](../../src/business_workbench/ocr/store.py)。

### `batch.cancelled`

阻止未完成任务继续执行或采用迟到结果；显式重试可解除。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)；[store.py](../../src/business_workbench/ocr/store.py)。

### `batch.created_at`

批次建立时的 UTC 微秒时间。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)；[store.py](../../src/business_workbench/ocr/store.py)。

### `batch.deleted_at`

软删除的 UTC 微秒起点；最新删除事实同时保存在独立加密治理账本。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)；[store.py](../../src/business_workbench/ocr/store.py)。

### `batch.governance_digest`

最后已应用的外部删除或恢复事实摘要；旧备份回放只取消未应用事实对应的旧任务，保留恢复后的显式重试。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)；[governance.py](../../src/business_workbench/ocr/governance.py)。

### `batch.partition_ref`

提交时授权分区；账号跨组织变化后不允许沿用旧分区。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)；[store.py](../../src/business_workbench/ocr/store.py)。

### `batch.request_digest`

规范请求摘要；同一请求引用携带不同元数据时拒绝。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)；[store.py](../../src/business_workbench/ocr/store.py)。

### `batch.request_ref`

客户端提交引用，在同一账号和分区内唯一。相同请求重发时对应原批次。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)；[store.py](../../src/business_workbench/ocr/store.py)。

### `batch.selection_json`

批次首次受理时固定的策略修订、模型身份、识别模式及完整参数；幂等重发不重新读取配置，首次执行沿用此选择。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)；[store.py](../../src/business_workbench/ocr/store.py)；[models.py](../../src/internal_plugins/ocr/models.py)。

### `batch.submitted_at`

首次提交识别的 UTC 微秒时间。该字段有值后，批次内的图片集合和内容固定。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)；[store.py](../../src/business_workbench/ocr/store.py)。

### `consumer.expires_at`

UTC 微秒租约截止；过期后才能接管，正在执行的旧尝试转为中断失败。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)；[store.py](../../src/business_workbench/ocr/store.py)。

### `consumer.owner_ref`

当前进程的随机所有权引用；正常关闭时清空。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)；[store.py](../../src/business_workbench/ocr/store.py)。

### `consumer.singleton`

固定唯一租约行。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)；[store.py](../../src/business_workbench/ocr/store.py)。

### `image.batch_ref`

所属批次；永久清理批次时级联移除。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)；[store.py](../../src/business_workbench/ocr/store.py)。

### `image.content_digest`

原图 SHA-256，用于相同内容重传幂等；不跨账号去重。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)；[store.py](../../src/business_workbench/ocr/store.py)。

### `image.failure_code`

上传或缺失正文的固定失败码，不包含原始异常或识别正文。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)；[store.py](../../src/business_workbench/ocr/store.py)。

### `image.filename`

仅供显示的原文件名，不解释为文件路径。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)；[store.py](../../src/business_workbench/ocr/store.py)。

### `image.height`

入库前从图片头检查的高度；与宽度共同限制像素量。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)；[store.py](../../src/business_workbench/ocr/store.py)。

### `image.image_ref`

服务端生成的 UUIDv7 图片引用。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)；[store.py](../../src/business_workbench/ocr/store.py)。

### `image.latest_attempt_ref`

最新尝试引用；只用于列表投影，不覆盖旧尝试。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)；[store.py](../../src/business_workbench/ocr/store.py)。

### `image.media_type`

已接受的 PNG 或 JPEG 媒体类型。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)；[store.py](../../src/business_workbench/ocr/store.py)。

### `image.position`

图片在批次内的零基顺序，同批次唯一。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)；[store.py](../../src/business_workbench/ocr/store.py)。

### `image.result_reserve`

首次尝试尚未建立时的结果空间预留；排队后转移给尝试。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)；[store.py](../../src/business_workbench/ocr/store.py)。

### `image.size_bytes`

声明原图字节数；上传须精确匹配。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)；[store.py](../../src/business_workbench/ocr/store.py)。

### `image.source_bytes`

原图实际字节或等待上传的预留；拒绝上传后归零。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)；[store.py](../../src/business_workbench/ocr/store.py)。

### `image.state`

pending 等待正文、ready 已接受或 failed 上传失败。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)；[store.py](../../src/business_workbench/ocr/store.py)。

### `image.width`

入库前从图片头检查的宽度；完整解码由隔离引擎复核。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)；[store.py](../../src/business_workbench/ocr/store.py)。

### `image_content.content`

最多 10 MiB 的原始上传字节，不转成 Base64 或日志正文。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)；[store.py](../../src/business_workbench/ocr/store.py)。

### `image_content.image_ref`

与图片元数据一一对应的引用。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)；[store.py](../../src/business_workbench/ocr/store.py)。

### `quota.account_ref`

账号引用；空字符串为实例总账，账号额度跨授权分区累计。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)；[store.py](../../src/business_workbench/ocr/store.py)。

### `quota.used_bytes`

实际保存载荷及在途预留的总字节数；回收站保持计数，永久清理才归还。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)；[store.py](../../src/business_workbench/ocr/store.py)。

### `result.attempt_ref`

对应的一次尝试引用；结果采用后不可被重试覆盖。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)；[store.py](../../src/business_workbench/ocr/store.py)。

### `result.content`

最多 4 MiB 的规范 UTF-8 JSON，包含文字、表格、原始输出及固定修订与参数。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)；[store.py](../../src/business_workbench/ocr/store.py)。

## 索引

### `attempt_active_image`

同一原图至多存在一个排队或运行中的尝试。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)。

### `attempt_image`

按图片分页读取全部历史尝试。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)。

### `attempt_queue`

按尝试引用领取最早未开始任务。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)。

### `batch_owner`

按原账号和分区读取有界批次历史。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)。

### `batch_recycle`

按软删除起点分批清理到期批次。

定义与读写实现：[schema.py](../../src/business_workbench/ocr/schema.py)。

## 约束

### `attempt.attempt_image_ref_fkey`

识别尝试以 image_ref 引用 wb_ocr.image(image_ref)，每次执行和重试归属指定图片；图片物理删除时级联删除全部尝试，再清理各尝试的结果。

定义与读写实现：[schema.py · POSTGRES_DDL](../../src/business_workbench/ocr/schema.py#L6)。

### `image.image_batch_ref_fkey`

图片以 batch_ref 引用 wb_ocr.batch(batch_ref)，确定所属上传批次；批次物理删除时级联删除图片，并沿图片外键清理原图及执行历史。

定义与读写实现：[schema.py · POSTGRES_DDL](../../src/business_workbench/ocr/schema.py#L6)。

### `image_content.image_content_image_ref_fkey`

原图载荷以 image_ref 引用 wb_ocr.image(image_ref)，每份原图属于已登记图片；图片物理删除时级联删除原图字节。

定义与读写实现：[schema.py · POSTGRES_DDL](../../src/business_workbench/ocr/schema.py#L6)。

### `result.result_attempt_ref_fkey`

识别结果以 attempt_ref 引用 wb_ocr.attempt(attempt_ref)，结果属于具体执行尝试；尝试物理删除时级联删除其结果载荷。

定义与读写实现：[schema.py · POSTGRES_DDL](../../src/business_workbench/ocr/schema.py#L6)。
