"""共享 CI 中间证据输入预算；最终上传报告另按其发布预算约束。"""

from typing import Final

# checkpoint 保存逐文件覆盖率和测试节点，报告消费者必须接纳同一有界输入。
MAX_CI_CHECKPOINT_BYTES: Final[int] = 32 * 1024 * 1024
