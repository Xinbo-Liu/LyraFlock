# 独立评测 PostgreSQL 暂存生命周期

系统将正式评测结果写入知识库。评测时产生的会话、消息和任务只放在暂存库中，不得纳入长期档案或 PostgreSQL 全量备份。宿主机执行和恢复评测时共用登记记录、独占锁和清理程序。
开发阶段的校准只能验证检索流程。正式评测前，还要单独确认暂存库已部署并可正常使用。

## 安装与消费者登记

先通过应用 PostgreSQL 安装器创建独立 `-evaluation` 实例，并按 generation 入口完成空库准备及发布。
它使用独立实例身份、database_id、端口和 PGDATA，不能与活动应用或知识库复用 cluster。
核心安装器生成的 `application-postgres.json`、角色文件、资源清单及各文件摘要仍是唯一数据库绑定来源。
登记入口按原绑定的 `production` 或 `workbench` 类型校验暂存资源，并拒绝带备份绑定的实例；
工作台评测使用独立工作台类型的暂存库，不借用活动工作台数据库或维护凭据。

然后创建 root:root `0600` 的注册请求文件，其闭集字段如下；路径必须是已批准资源内的绝对路径：

```json
{
  "application_binding": "/approved/evaluation/control/application-postgres.json",
  "active_profile_file": "/approved/application/secrets/app_core.json",
  "registration_file": "/approved/knowledge/config/evaluation-postgres.json",
  "runtime_secret_file": "/approved/knowledge/config/secrets/application_evaluation_postgres"
}
```

使用该实例已登记的解释器、代码目录运行以下入口，`--expected-digest` 必须为请求文件原始字节的 SHA-256：

```text
python -B -m scripts.operations.evaluation_postgres --request <request.json> --expected-digest <sha256>
```

安装器核对源绑定和活动应用身份，只复制 `app_core/runtime` Secret，并创建固定 root helper、独占锁、
持久 fence、精确命名的 systemd service/timer。注册材料写入原资源清单，首次真实清理成功后才启用 timer。
工作台类型暂存库如尚未登记容量采样器，登记入口会基于其 PGDATA 和维护角色创建、登记并启动独立采样器；
已有采样器必须匹配该数据库身份和已登记摘要，采样定时器不可用时禁止交付评测 Secret。
维护凭据保留在源实例 root 私密配置中，不交付工作器。现有文件、已有消费者或摘要漂移会拒绝覆盖。
安装中断留下材料供核查；没有恢复 timer 和完整资源登记时，宿主不能交付运行 Secret。

## 运行与恢复

两个宿主入口在复制 Secret 前核对消费者登记、源绑定摘要、固定 helper、timer 和精确 Secret 字节。
容器创建后、第一次启动前，宿主持有专用实例的同一内核独占锁；先完成旧 pending 义务，再清空暂存库，
最后持久登记本次完整容器 ID 和配置摘要。未完成这些步骤不能启动评测工作器。

正常退出和取消均先停止原容器、确认运行角色没有剩余连接，再按根策略清理暂存内容。清理器从已经
核对结构身份的 PostgreSQL 目录读取删除级联：会话带走消息、事实、回执、附件及其字节块，任务带走轮次
及输出；审计引用占位在业务根删除后清空。未归类的持久表或会被级联删除的保留表均阻断清理。

`storage_metadata` 的控制行、模型和插件配置修订保留；清理前后在同一事务内完整读取这些表并比较摘要，
配置历史按有界窗口读取。回执逐表列出直接清理、级联和保留的原因。随后真实执行关系重写及在线 WAL
退休，取得证据后才将 fence 标记为 clean，并允许宿主发布评测执行回执。

任何连接、提交、容器身份或物理证明结果未知都保留原 operation_ref、revision 和 pending fence。
每 60 秒运行的 root 恢复单元只在独占锁空闲时接管；它只能停止 fence 中同一完整 ID 和配置的孤儿容器，
不能停止活动应用或另一评测。Docker 将默认 OOM 开关表示为 `false` 或 `null` 时，两种表示按等价处理；
其余配置仍须匹配原摘要。原宿主崩溃后的回执续接也必须先完成暂存清理。

## 验证范围

[暂存清理集成测试](../../tests/integration/storage/test_evaluation_postgres_staging.py)验证活跃 runtime 连接
阻断清理；连接退出后，消息、附件及字节块级联删除、旧关系和在线 WAL 退休，metadata seed 与两类配置
修订保留，运行池可以重新启动。
[生命周期故障测试](../../tests/unit/storage/test_evaluation_postgres_lifecycle.py)验证连接结果未知时保留
原 pending 义务，以及暂存实例在文件或数据库副作用前拒绝备份。两个宿主入口还核对消费者登记，
不能仅凭 Secret 的实例名后缀接受暂存库。

这些测试验证清理和拒绝行为。实际部署还须核验独立资源登记、定时单元启用、宿主中断后的清理接续及
评测调度，并将运行证据绑定到部署提交；测试通过本身不证明目标宿主已完成安装。
