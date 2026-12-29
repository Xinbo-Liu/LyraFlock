"""集中持有知识容器的独占标签命名空间与镜像继承例外。"""

from typing import Final

LYRAFLOCK_KB_EXCLUSIVE_LABEL_NAMESPACES_V1: Final[tuple[str, ...]] = ("com.lyraflock-kb.",)
LYRAFLOCK_KB_IMMUTABLE_IMAGE_LABEL_FIELDS_V1: Final[frozenset[str]] = frozenset(
    {
        "com.lyraflock-kb.build-input-manifest-digest",
        "com.lyraflock-kb.image-code",
        "com.lyraflock-kb.project-runtime-wheel-sha256",
    }
)

__all__ = ["LYRAFLOCK_KB_EXCLUSIVE_LABEL_NAMESPACES_V1", "LYRAFLOCK_KB_IMMUTABLE_IMAGE_LABEL_FIELDS_V1"]
