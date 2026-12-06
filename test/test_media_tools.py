"""取图工具：`MediaArchiveLookup.resolve` 与 `ViewImageTool.call`。

按「一个测试对应一个函数、函数内用多组输入」组织：每个测试构造一批输入，断言
返回值，不拆成一堆小用例。
"""

from __future__ import annotations

import asyncio
import base64
import pathlib
import sys
import tempfile
import types

PLUGIN_DIR = pathlib.Path(__file__).resolve().parent.parent
PKG = "chat_memory"

if PKG not in sys.modules:
    pkg = types.ModuleType(PKG)
    pkg.__path__ = [str(PLUGIN_DIR)]
    sys.modules[PKG] = pkg

# 桩：astrbot.core.agent.tool（FunctionTool / ToolExecResult）
if "astrbot" not in sys.modules:
    sys.modules["astrbot"] = types.ModuleType("astrbot")
_api = sys.modules.get("astrbot.api") or types.ModuleType("astrbot.api")
_api.logger = getattr(_api, "logger", None) or __import__("logging").getLogger("t")
sys.modules["astrbot.api"] = _api
sys.modules["astrbot"].api = _api

for name in ("astrbot.core", "astrbot.core.agent"):
    sys.modules.setdefault(name, types.ModuleType(name))
_tool = types.ModuleType("astrbot.core.agent.tool")


class _FunctionTool:
    name = ""
    description = ""
    parameters = {}

    def __init__(self, **kwargs):
        for key, value in kwargs.items():
            setattr(self, key, value)


_tool.FunctionTool = _FunctionTool
_tool.ToolExecResult = object
sys.modules["astrbot.core.agent.tool"] = _tool

# test_takeover.py 在同进程把 sys.modules["sqlalchemy"] 换成桩，`resolve` 内部的
# `from sqlalchemy import text` 就会拿到 object()。这里留一份真模块，测试里换回去。
_real_sqlalchemy = sys.modules.get("sqlalchemy")
if _real_sqlalchemy is None:
    try:
        import sqlalchemy as _real_sqlalchemy  # noqa: F401
    except Exception:  # noqa: BLE001
        _real_sqlalchemy = None

_mod = types.ModuleType(f"{PKG}.media_tools")
sys.modules[f"{PKG}.media_tools"] = _mod
exec(
    compile(
        (PLUGIN_DIR / "media_tools.py").read_text(encoding="utf-8"),
        "media_tools.py",
        "exec",
    ),
    _mod.__dict__,
)
setattr(sys.modules[PKG], "media_tools", _mod)


class _StubLookup:
    def __init__(self, mapping):
        self.mapping = mapping

    async def resolve(self, media_id):
        return self.mapping.get(media_id)


def _tool_with(mapping):
    return _mod.ViewImageTool(lookup=_StubLookup(mapping))


def _run(coro):
    return asyncio.run(coro)


# ── MediaArchiveLookup.resolve ────────────────────────────────────────


def test_archive_lookup_resolve():
    """media_id → 归档文件路径。一组输入覆盖全部返回分支。

    这个函数值得测的原因：它把 `media_id` 翻译成 `media/<YYYYMM>/<file_name>`，
    月份格式（`2026-11` → `202611`）是**唯一一处格式换算**。写错了工具对全库取图
    都落空，返回 None 后被上层报成「图已被清理」——用户以为归档坏了，日志里只有
    我刚补的两条 WARNING 能提示。

    输入用真实目录布局（临时目录 + 真的写文件），不是桩路径。
    """
    saved_sa = sys.modules.get("sqlalchemy")
    if _real_sqlalchemy is not None:
        sys.modules["sqlalchemy"] = _real_sqlalchemy
    try:
        _run_resolve_cases()
    finally:
        if saved_sa is not None:
            sys.modules["sqlalchemy"] = saved_sa


def _run_resolve_cases():
    # 桩 session：row 就是归档行 (file_name, created_at) 或 None
    class _Row:
        def __init__(self, data):
            self._data = data

        def first(self):
            return self._data

    class _Sess:
        def __init__(self, row):
            self.row = row

        async def execute(self, stmt, params):
            return _Row(self.row)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    def _lookup(media_dir, row):
        class _L(_mod.MediaArchiveLookup):
            def __init__(self):
                self.async_session = lambda: _Sess(row)
                self.media_dir = pathlib.Path(media_dir)
                self.table = "chat_memory_media_archive"

        return _L()

    with tempfile.TemporaryDirectory() as tmp:
        media_dir = pathlib.Path(tmp) / "media"
        # 真实布局：media/202611/abc.jpg
        real = media_dir / "202611" / "abc.jpg"
        real.parent.mkdir(parents=True)
        real.write_bytes(b"jpeg-bytes")

        cases = [
            # (场景, 归档行, 期望)
            ("正常命中（月份 2026-11 → 202611）",
             ("abc.jpg", "2026-11-20 10:00:00"), real),
            ("查不到归档行", None, None),
            ("文件名空", ("", "2026-11-20 10:00:00"), None),
            ("created_at 为 NULL", ("abc.jpg", None), None),
            ("created_at 格式坏（无法取月份）",
             ("abc.jpg", "not-a-date"), None),
            ("行里有记录但文件已不在",
             ("gone.jpg", "2026-11-20 10:00:00"), None),
        ]
        for label, row, expect in cases:
            got = _run(_lookup(media_dir, row).resolve("m1"))
            assert got == expect, f"{label}: 期望 {expect!r}，实际 {got!r}"

        # media_id 为空：一次都不查库（连 session 都不该建）
        assert _run(_lookup(media_dir, ("abc.jpg", "2026-11-20")).resolve("")) is None


# ── ViewImageTool.call ────────────────────────────────────────────────


def test_view_image_tool_call():
    """工具调用的返回形态与失败分支。一组输入覆盖。

    值得测的原因：**失败必须显式报错**。返回空串或空内容时，模型会以为"这张图是
    空的"进而对用户瞎答，而链路不抛异常、界面显示"调用成功"。

    成功路径只断言"返回的是可用的图片内容"——base64 具体怎么编码、mimeType 填什么
    读代码可见，不在这里重复。
    """
    with tempfile.TemporaryDirectory() as tmp:
        jpg = pathlib.Path(tmp) / "a.jpg"
        jpg.write_bytes(b"hello-image")

        # 成功：返回 ImageContent，解码后与原字节一致
        tool = _tool_with({"m1": jpg})
        result = _run(tool.call(None, media_id="m1"))
        assert not isinstance(result, str), "成功时应返回 CallToolResult 而非错误串"
        content = result.content[0]
        assert content.type == "image"
        assert base64.b64decode(content.data) == b"hello-image"

        # 查不到 → Error 且回显 id
        missing = _run(_tool_with({}).call(None, media_id="absent"))
        assert isinstance(missing, str) and missing.startswith("Error:")
        assert "absent" in missing

        # 底层查询抛异常 → Error 且带异常类型（不能吞成空）
        class _Boom:
            async def resolve(self, media_id):
                raise RuntimeError("db down")

        boom = _run(_mod.ViewImageTool(lookup=_Boom()).call(None, media_id="m1"))
        assert isinstance(boom, str) and boom.startswith("Error:")
        assert "RuntimeError" in boom

        # 超过上限 → Error（读进来会 base64 撑爆上下文，而工具照样"成功"）
        orig_max = _mod.MAX_IMAGE_BYTES
        try:
            _mod.MAX_IMAGE_BYTES = 4
            big = _run(_tool_with({"m1": jpg}).call(None, media_id="m1"))
            assert isinstance(big, str) and big.startswith("Error:")
        finally:
            _mod.MAX_IMAGE_BYTES = orig_max
