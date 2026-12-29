"""集中声明 Settings 分域复用的容量单位，以及身份引用、本地路径和实现选择字段的展示合同文本。"""

from __future__ import annotations

_GIB = 1024 * 1024 * 1024
_MIB = 1024 * 1024
_RUNTIME_LABEL_VALUE_CONTRACT = "1–128 字符脱敏短标签；不得含空白、URL scheme、正反斜杠或路径"
_SAFE_IDENTITY_REF_VALUE_CONTRACT = "1–128 字符安全引用；不得含空白、URL、IP、host:port、路径、连接串或凭据形态"
_MANAGED_STORAGE_REF_VALUE_CONTRACT = (
    "1–128 字符且以 ASCII 字母数字开头；后续仅允许字母数字、点、下划线、波浪线或连字符"
)
_LOCAL_PATH_VALUE_CONTRACT = "非空本地路径且不得为 URL；相对路径按显式 application_root 展开并禁止越界"
_OPTIONAL_CREDENTIAL_PATH_VALUE_CONTRACT = (
    "空，或不含 URL scheme、NUL/换行的本地文件路径；相对路径按显式 application_root 展开并禁止越界"
)
_MODEL_PROVIDER_REF_VALUE_CONTRACT = "空，或以小写字母开头、仅含小写字母/数字/下划线并以 _v<正整数> 结尾的版本化引用"
_IMPLEMENTATION_OPTIONS_VALUE_CONTRACT = (
    "关闭时必须为空；启用时最多 32 个分号分隔 key=value：key 为最长 64 字符的安全小写 token，"
    "value 非空、不含分号/控制字符且最长 1024 字符；所选实现拒绝未知 key"
)
