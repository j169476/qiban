"""Supply the desktop QQ connector with version-checked files from the user's installation."""
import os
import shutil
import tempfile
from pathlib import Path

from companion_core.errors import AssistantError
from companion_qq.native_resources import matches, runtime_lock, verify_runtime

SUPPORT_FILES = {"node.exe", "QQNT.dll"}


def user_runtime():
    return Path(os.environ["LOCALAPPDATA"]) / "QibanComponents" / "QQ" / runtime_lock()["qq"]


def runtime_path(bundled):
    bundled = Path(bundled)
    return bundled if bundled.is_dir() else user_runtime()


def import_local(source, support, target=None):
    """Publish a complete immutable file set. Partial imports cannot replace a working version."""
    source, support = Path(source), Path(support)
    target = Path(target) if target is not None else user_runtime()
    if not source.is_dir() or source.is_symlink():
        raise AssistantError("qq_native_resources_path", "请选择现有 QQ 安装目录或旧版栖伴的 QQ 组件目录。")
    if target.is_dir():
        return verify_runtime(target)
    lock = runtime_lock()
    bases = [source, source / "versions" / lock["qq"], source / lock["qq"]]
    directories = [source / "resources" / "qq", *bases,
                   *(p / "resources" / "app" for p in bases)]
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".import-") as tmp:
        staged = Path(tmp) / "verified"
        staged.mkdir()
        for entry in lock["files"]:
            name = entry["path"]
            candidates = [support, *directories] if name in SUPPORT_FILES else directories
            original = next((d / name for d in candidates if matches(d / name, entry)), None)
            if original is None:
                raise AssistantError("qq_native_resources_invalid",
                                     "当前所选目录缺少匹配的 QQ " + lock["qq"] + " 组件：" + name)
            shutil.copyfile(original, staged / name)
        result = verify_runtime(staged)
        try:
            staged.rename(target)
        except OSError:
            if not target.is_dir():
                raise
            return verify_runtime(target)
    return result
