"""兼容别名：指向 `sugar_assistant.apps.feishu.channels.web_api`。"""
from __future__ import annotations

import sys

from .apps.feishu.channels import web_api as _impl

sys.modules[__name__] = _impl
