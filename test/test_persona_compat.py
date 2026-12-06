"""persona 解析的跨版本适配：围绕两个函数各写一个测试。

按「一个测试对应一个函数、函数内多组输入」组织。

为什么这两个函数值得测：4.29 与 4.30 的 `resolve_selected_persona` 签名不兼容，
但两边**都不会报出可辨认的错误表面**——调用方普遍 `except Exception: return ""`，
于是"签名错"退化成"取不到 persona → 跳过过滤"：记录按错误人格归档、读侧 persona
过滤整个失效，而日志安静、页面正常。所以版本判定必须准。
"""

from __future__ import annotations

import importlib.util
import pathlib
import sys
import types
from unittest.mock import patch

PLUGIN_DIR = pathlib.Path(__file__).resolve().parent.parent
PKG = "chat_memory"

if PKG not in sys.modules:
    pkg = types.ModuleType(PKG)
    pkg.__path__ = [str(PLUGIN_DIR)]
    sys.modules[PKG] = pkg

mod = types.ModuleType(f"{PKG}.persona_compat")
sys.modules[f"{PKG}.persona_compat"] = mod
exec(compile((PLUGIN_DIR / "persona_compat.py").read_text(encoding="utf-8"),
             "persona_compat.py", "exec"), mod.__dict__)
setattr(sys.modules[PKG], "persona_compat", mod)


class _HostSwapper:
    """临时把 `sys.modules["astrbot"]` 换成指定版本号的桩，退出时还原。"""

    def __init__(self, version):
        self.version = version
        self._saved = None

    def __enter__(self):
        self._saved = sys.modules.get("astrbot")
        stub = types.ModuleType("astrbot")
        if self.version is not None:
            stub.__version__ = self.version
        sys.modules["astrbot"] = stub
        return self

    def __exit__(self, *exc):
        if self._saved is None:
            sys.modules.pop("astrbot", None)
        else:
            sys.modules["astrbot"] = self._saved
        return False


def test_host_version_parses_version_strings():
    """`_host_version()` 把宿主版本串解析成 (major, minor)；解析不了返回 None。

    这函数的全部复杂度就是**字符串切分**：版本串的形态在实际部署里五花八门
    （`4.29.4`、`4.30.0-beta.1`、只写主版本的 `5.0`、被改坏的 `dev`、缺失）。
    切错一位就会选错签名实现，而错误表现只是"persona 过滤不生效"，不会报错。

    多组输入一次覆盖全部形态。
    """
    cases = [
        # (版本串, 期望 (major, minor) 或 None, 说明)
        ("4.29.4", (4, 29), "常规三段"),
        ("4.30.3", (4, 30), "跨版本边界"),
        ("4.30.0-beta.1", (4, 30), "带预发布后缀，后缀不影响主次版本"),
        ("5.0", (5, 0), "两段"),
        ("5", (5, 0), "只有主版本 → minor 补 0"),
        ("4", (4, 0), "只有主版本 → minor 补 0"),
        ("10.2.0", (10, 2), "两位数主版本"),
        ("", None, "空串 → 交给结构性标志"),
        ("dev", None, "非数字开头"),
        ("beta4.30", None, "前缀非数字"),
        (".4.30", None, "首段为空"),
        ("4.x", (4, 0), "minor 非数字 → 当 0（只关心主版本）"),
    ]
    for raw, expect, label in cases:
        with _HostSwapper(raw):
            got = mod._host_version()
            assert got == expect, f"{label}（{raw!r}）: 期望 {expect!r}，实际 {got!r}"

    # 宿主模块根本没进 sys.modules：不能凭空猜一个版本
    saved = sys.modules.pop("astrbot", None)
    try:
        assert mod._host_version() is None, "宿主缺失时必须返回 None"
    finally:
        if saved is not None:
            sys.modules["astrbot"] = saved


def test_uses_new_persona_api_picks_implementation():
    """`_uses_new_persona_api()` 决定走新签名还是旧签名。

    判定顺序是「版本号优先，缺失才看结构性标志」，两组输入分别验证：
    - 版本号能判定时，结构性标志**不得**影响结果（beta 包里的同名模块曾把 4.29.4
      判成 4.30，于是旧版上抛 TypeError 被吞成空 persona）；
    - 版本号缺失时按 `session_overrides` 模块是否存在判断。

    注意：这里测的不是 `>=` 这个比较，而是**整条判定链在真实输入上的输出**——
    「哪个版本走哪条路」是这份适配的全部行为。
    """
    # 版本号能判定：结构标志即使可探测也不改变结果
    for raw, expect_new in [
        ("4.29.4", False),
        ("4.30.0", True),      # 边界：正好 4.30 用新签名
        ("4.31.2", True),
        ("5.0.0", True),
        ("3.99.0", False),
    ]:
        with _HostSwapper(raw):
            with patch.object(importlib.util, "find_spec", return_value=object()):
                assert mod._uses_new_persona_api() is expect_new, raw

    # 版本号缺失：按结构性标志判断
    with _HostSwapper(None):
        # 探测到 session_overrides → 新 API
        with patch.object(importlib.util, "find_spec", return_value=object()):
            assert mod._uses_new_persona_api() is True
        # 探测不到 → 旧 API（"探测不到"不等于"新版有它"）
        with patch.object(importlib.util, "find_spec", return_value=None):
            assert mod._uses_new_persona_api() is False
        # find_spec 抛异常（宿主包未加载时就是这样）→ 同样当不存在，不能冒泡
        with patch.object(importlib.util, "find_spec",
                          side_effect=ModuleNotFoundError("no astrbot")):
            assert mod._uses_new_persona_api() is False


def test_has_event_store_detects_conversation_store():
    """`has_event_store()` 决定清史走"直接写历史"还是"让出本轮 writer"。

    测哪个函数：`has_event_store()`。
    改错会怎样：判成"没有事件存储"就会在 4.30 上直接 `update_conversation(history=[])`，
    而那次写入同样改对话位置 → 主 runner 的乐观锁失效 → **每轮都抛
    ConversationConflictError，整轮失败**；反过来判成"有"，在 4.29 上会让出
    `req.conversation`（旧版没有重放机制，本轮 prompt 里就少了历史）。

    覆盖：版本号能判定时（结构标志不得影响结果）、版本号缺失时（看模块能否找到）、
    探测抛异常（宿主包未加载）。
    """
    # 版本号能判定：find_spec 即使说"有"也不影响 4.29 的结果
    for raw, expect in [
        ("4.29.4", False),
        ("4.30.3", True),      # 边界：事件存储从 4.30 才有
        ("4.30.0-beta.1", True),
        ("5.0.0", True),
        ("3.99.0", False),
        ("4.x", False),        # minor 非数字按 0 → 当 4.0，没有事件存储
    ]:
        with _HostSwapper(raw):
            with patch.object(importlib.util, "find_spec", return_value=object()):
                assert mod.has_event_store() is expect, raw
            with patch.object(importlib.util, "find_spec", return_value=None):
                assert mod.has_event_store() is expect, raw

    # 版本号缺失：按是否带 4.30 的对话事件存储模块判断
    with _HostSwapper(None):
        with patch.object(importlib.util, "find_spec", return_value=object()):
            assert mod.has_event_store() is True
        with patch.object(importlib.util, "find_spec", return_value=None):
            assert mod.has_event_store() is False
        with patch.object(importlib.util, "find_spec",
                          side_effect=ModuleNotFoundError("no astrbot")):
            assert mod.has_event_store() is False

