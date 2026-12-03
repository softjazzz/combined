"""LX0609 质控结果修改建议与一键复制功能开关的持久化存储。

只管理结果页展示与复制辅助的运行开关：
- 使用跨平台文件锁与原子替换落盘，不修改任何质控任务、历史结果或数据库表；
- 绝不参与规则引擎判定、任务设置指纹或默认启用规则范围。
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, StrictBool

from ...core.settings import get_settings


class RemediationCopyControlError(ValueError):
    """开关状态无法读取或保存。"""


class RemediationCopyControlConflict(RemediationCopyControlError):
    """并发更新版本冲突。"""


class RemediationCopyControl(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: Literal[1] = 1
    enabled: StrictBool = True
    revision: int = Field(default=0, ge=0, strict=True)
    updated_at: str | None = None
    updated_by: str | None = None


def state_directory(settings=None) -> Path:
    cfg = settings if settings is not None else get_settings()
    configured = getattr(cfg, "LUXIAN_0609_REMEDIATION_COPY_STATE_DIR", None)
    if isinstance(configured, str) and configured.strip():
        return Path(configured.strip())
    return Path(__file__).resolve().parents[3] / "data" / "lx0609_remediation_copy"


def load_remediation_copy_control(
    settings=None,
) -> tuple[RemediationCopyControl, Literal["file", "environment"]]:
    cfg = settings if settings is not None else get_settings()
    path = state_directory(cfg) / "settings.json"
    try:
        if path.exists():
            control = RemediationCopyControl.model_validate_json(
                path.read_text(encoding="utf-8")
            )
            return control, "file"
    except (OSError, ValueError) as exc:
        raise RemediationCopyControlError("修改建议与一键复制开关配置无法读取，请检查配置文件") from exc
    default_enabled = bool(getattr(cfg, "LUXIAN_0609_REMEDIATION_COPY_ENABLED", True))
    return RemediationCopyControl(enabled=default_enabled), "environment"


def is_remediation_copy_enabled(settings=None) -> bool:
    current, _ = load_remediation_copy_control(settings)
    return bool(current.enabled)


def _atomic_write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.{uuid4().hex}.tmp")
    try:
        with temporary.open("x", encoding="utf-8", newline="\n") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except OSError as exc:
        raise RemediationCopyControlError("修改建议与一键复制开关保存失败") from exc
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


@contextmanager
def _write_lock(directory: Path):
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "settings.lock").open("a+b") as stream:
        if os.name == "nt":
            import msvcrt

            if stream.tell() == 0:
                stream.write(b"0")
                stream.flush()
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield
        finally:
            if os.name == "nt":
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def save_remediation_copy_control(
    *,
    enabled: bool,
    actor: str,
    expected_revision: int | None = None,
    settings=None,
) -> RemediationCopyControl:
    cfg = settings if settings is not None else get_settings()
    try:
        with _write_lock(state_directory(cfg)):
            current, _ = load_remediation_copy_control(cfg)
            if expected_revision is not None and current.revision != expected_revision:
                raise RemediationCopyControlConflict("配置已被其他管理员更新，请刷新后重试")
            updated = RemediationCopyControl(
                enabled=bool(enabled),
                revision=current.revision + 1,
                updated_at=datetime.now(timezone.utc).isoformat(),
                updated_by=str(actor or "system-admin").strip() or "system-admin",
            )
            _atomic_write(state_directory(cfg) / "settings.json", updated.model_dump())
            return updated
    except RemediationCopyControlConflict:
        raise
    except OSError as exc:
        raise RemediationCopyControlError("修改建议与一键复制开关正在更新或无法保存，请稍后重试") from exc
