"""兼容别名：指向 `sugar_assistant.apps.feishu.channels.official_worker`。"""
from __future__ import annotations

import sys

from ..apps.feishu.channels import official_worker as _impl

if __name__ == "__main__":
    raise SystemExit(_impl.main())

sys.modules[__name__] = _impl
