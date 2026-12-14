"""测试环境隔离：任何 app 模块导入前把 WEBUI_DB 指到临时库，避免误伤生产库。"""
from __future__ import annotations

import os
import tempfile

_TMP_DIR = tempfile.mkdtemp(prefix="proxy-check-test-")
os.environ["WEBUI_DB"] = os.path.join(_TMP_DIR, "test.db")
