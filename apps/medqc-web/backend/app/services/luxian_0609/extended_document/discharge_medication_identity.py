"""出院医嘱与正式处方共享的药名核对口径。"""

import re
from typing import Any

from .shared import _clean


SAFE_MEDICATION_IDENTITY_SUFFIX = (
    r"(?:钙|钠|镁)?(?:肠溶|缓释|控释|软)?(?:片|胶囊|颗粒|糖浆|口服液)"
)


def medication_identity_matches(documented_name: Any, prescription_name: Any) -> bool:
    """只接受精确药名或现有有限盐型/剂型后缀，不做泛品牌、片段或相似匹配。"""

    # 正文与处方同口径去掉括注（如采购标记“(JC)”、规格），否则正文照抄处方名时
    # 永远对不上（1022 C17）。
    documented = medication_name_without_annotation(documented_name)
    prescribed = medication_name_without_annotation(prescription_name)
    if not documented or not prescribed:
        return False
    if documented == prescribed:
        return True
    # 正文剂型写法与处方不同（“丁苯酞胶囊”对“丁苯酞软胶囊”）时按去剂型后的药名比对。
    base = re.sub(SAFE_MEDICATION_IDENTITY_SUFFIX + r"$", "", documented)
    if len(base) < 3:
        return False
    return bool(
        re.fullmatch(
            re.escape(base) + SAFE_MEDICATION_IDENTITY_SUFFIX,
            prescribed,
        )
    )


def medication_name_without_annotation(name: Any) -> str:
    return re.sub(r"[（(][^）)]*[）)]", "", _clean(name)).strip()
