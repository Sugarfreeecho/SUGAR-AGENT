"""机主依赖区：``<root>/.config/python-site``。

覆盖升级与主动卸载都会保留 ``.config``（见 packaging/nsis/installer.nsh），
而安装目录内的 ``python\\Lib\\site-packages`` 在主动卸载时会被清理。机主自己
装的第三方包装到这里，升级与卸载都不会丢。

注入顺序放在 ``sys.path`` 末尾：内置依赖优先，机主安装的同名包只在内置缺失时补位。
"""

from __future__ import annotations

import os
import site
import sys
from pathlib import Path

try:  # 生产环境按扁平模块导入（app/ 在 sys.path 上）
    from config_paths import config_dir
except ImportError:  # 以 app.* 包路径导入时（测试 / 工具脚本）
    from app.config_paths import config_dir


ROOT = Path(__file__).resolve().parents[1]
SITE_DIR_NAME = "python-site"
ENV_OVERRIDE = "AGENT_HOST_SITE_DIR"


def host_site_dir(root: Path | str | None = None) -> Path:
    """返回升级后仍然存在的机主依赖目录（可用 env 覆盖，便于测试与自定义）。"""

    override = os.getenv(ENV_OVERRIDE, "").strip()
    if override:
        return Path(override).expanduser().resolve()
    base = Path(root).resolve() if root is not None else ROOT
    if __package__:
        from .mac_profile import DATA, PACKAGED
    else:
        from mac_profile import DATA, PACKAGED
    if PACKAGED and base == ROOT:
        return DATA / SITE_DIR_NAME
    return config_dir(base) / SITE_DIR_NAME


def ensure_host_site_on_path(
    root: Path | str | None = None,
    *,
    create: bool = True,
) -> Path:
    """把机主依赖目录追加进 ``sys.path``（同时处理目录内的 ``.pth``）。"""

    directory = host_site_dir(root)
    if __package__:
        from .mac_profile import DATA, PACKAGED
    else:
        from mac_profile import DATA, PACKAGED
    # Preserve the old order: distribution, extras previously in the
    # application interpreter, then the owner's explicitly installed site.
    overlay = DATA / "python-overlay"
    if PACKAGED and overlay.is_dir() and str(overlay) not in sys.path:
        sys.path.append(str(overlay))
    if create:
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError:
            # 只读/被占用时不影响启动，装包阶段会再次报出具体原因。
            return directory
    if directory.is_dir():
        resolved = os.path.normcase(os.path.abspath(str(directory)))
        existing = {
            os.path.normcase(os.path.abspath(item))
            for item in sys.path
            if item
        }
        if resolved not in existing:
            site.addsitedir(str(directory))
    return directory
