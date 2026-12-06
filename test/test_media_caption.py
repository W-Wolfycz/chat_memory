"""图片识图描述的留存与渲染。

守的静默失效（都是"跑一遍、看一眼都正常，但行为已经错了"）：

1. **caption 没被认出来**：正则/字段名写错时 ``extract_caption_text`` 返回空串，程序
   继续跑、不报错，只是历史图片永远退回 ``<cm_image/>``——用户以为存了描述，实际一条
   都没存。
2. **多图错位**：一条消息带两张图，caption 按 media 顺序对不上，会把 A 图的描述贴到
   B 图上。页面/上下文看起来完全正常，只有对着原图才发现张冠李戴。
3. **无描述时伪造内容**：没有 caption 却渲染出 ``<cm_image></cm_image>`` 或占位文本，
   模型会以为"看得见但内容为空"，进而对用户瞎答。
"""

from __future__ import annotations

import pathlib
import sys
import types

PLUGIN_DIR = pathlib.Path(__file__).resolve().parent.parent
PKG = "chat_memory"

if PKG not in sys.modules:
    pkg = types.ModuleType(PKG)
    pkg.__path__ = [str(PLUGIN_DIR)]
    sys.modules[PKG] = pkg

# context_builder 依赖 relation_codec / qq_face，先按路径加载
for _name in ("relation_codec", "qq_face"):
    _mod = types.ModuleType(f"{PKG}.{_name}")
    sys.modules[f"{PKG}.{_name}"] = _mod
    exec(
        compile(
            (PLUGIN_DIR / f"{_name}.py").read_text(encoding="utf-8"), _name, "exec"
        ),
        _mod.__dict__,
    )
    setattr(sys.modules[PKG], _name, _mod)

if "astrbot.api" not in sys.modules:
    _ab = sys.modules.setdefault("astrbot", types.ModuleType("astrbot"))
    _api = types.ModuleType("astrbot.api")
    _api.logger = __import__("logging").getLogger("chat_memory.test")
    _ab.api = _api
    sys.modules["astrbot.api"] = _api

_caption = types.ModuleType(f"{PKG}.media_caption")
sys.modules[f"{PKG}.media_caption"] = _caption
exec(
    compile(
        (PLUGIN_DIR / "media_caption.py").read_text(encoding="utf-8"),
        "media_caption.py",
        "exec",
    ),
    _caption.__dict__,
)
setattr(sys.modules[PKG], "media_caption", _caption)

_builder = types.ModuleType(f"{PKG}.context_builder")
sys.modules[f"{PKG}.context_builder"] = _builder
exec(
    compile(
        (PLUGIN_DIR / "context_builder.py").read_text(encoding="utf-8"),
        "context_builder.py",
        "exec",
    ),
    _builder.__dict__,
)
setattr(sys.modules[PKG], "context_builder", _builder)

# image_label 在 relation_codec 里，单独接一份便于直接断言
_relation = sys.modules[f"{PKG}.relation_codec"]


class _Part:
    def __init__(self, text):
        self.text = text


def _rel(*image_ids):
    return {
        "v": 1,
        "mentions": [],
        "media": [{"kind": "image", "id": mid} for mid in image_ids],
        "reply": None,
    }


def test_extract_caption_from_parts():
    """核心的 caption 必须被认出来；不认识就等于永远没有描述。"""
    parts = [
        _Part("普通文本"),
        _Part("<image_caption>一只橘猫趴在窗台</image_caption>"),
    ]
    assert _caption.extract_caption_text(parts) == "一只橘猫趴在窗台"
    # dict 形态（部分插件路径）同样要认
    assert (
        _caption.extract_caption_text(
            [{"text": "<image_caption>截图</image_caption>"}]
        )
        == "截图"
    )
    # 没有 caption 时返回空串，不能凭空造内容
    assert _caption.extract_caption_text([_Part("hi")]) == ""
    assert _caption.extract_caption_text([]) == ""


def test_image_tags_keep_id_and_caption_in_place():
    """图片标签的两条不变量：**始终带 id**、**多图描述不串位**、描述要转义。

    守的静默失效（渲染看起来完全正常）：
    - **id 丢失**（无描述时退化成裸 ``<cm_image/>``）：模型靠 id 调 cm_view_image
      取原图，丢了等于取图入口直接消失，而上下文里看不出任何异常；
    - **多图串位**：一条消息两张图时，第 n 个占位必须配第 n 张图的描述。挂错了
      上下文照样可读，只有对着原图才发现张冠李戴；
    - **描述未转义**：描述里的 ``<b>`` 会破坏标签结构，模型收到的是坏数据但文本
      仍可读。
    """
    # 单图路径（纯媒体）：带 id、带描述；无描述仍要带 id
    pure = _builder.TakeoverContextBuilder(
        media_kinds={"image"}, image_captions={"m1": "一只橘猫"}
    )
    pure_record = {"relation_data": _rel("m1"), "content_kind": ["image"]}
    assert pure._with_media_placeholders(pure_record, "") == (
        '<cm_image id="m1">一只橘猫</cm_image>'
    )
    bare = _builder.TakeoverContextBuilder(media_kinds={"image"})
    assert bare._with_media_placeholders(pure_record, "") == '<cm_image id="m1"/>'

    # 直接测 image_label：无描述带 id、旧数据无 id 不崩
    label = _relation.image_label({"kind": "image", "id": "abc123"}, "")
    assert 'id="abc123"' in label and label.endswith("/>")
    assert _relation.image_label({"kind": "image"}, "") == "<cm_image/>"

    # 描述里的尖括号必须转义
    escaper = _builder.TakeoverContextBuilder(
        media_kinds={"image"}, image_captions={"m1": "含 <b> 标签的截图"}
    )
    escaped = escaper._with_media_placeholders(pure_record, "")
    assert "<b>" not in escaped and "&lt;b&gt;" in escaped

    builder = _builder.TakeoverContextBuilder(
        media_kinds={"image"}, image_captions={"m1": "猫", "m2": "狗"}
    )
    content = "先看 <cm_image/> 再看 <cm_image/>"
    out = builder._apply_image_captions({"relation_data": _rel("m1", "m2")}, content)
    assert out == (
        '先看 <cm_image id="m1">猫</cm_image> 再看 <cm_image id="m2">狗</cm_image>'
    )

    # 只有第二张有描述：两处都必须带 id，第一处无描述但可取图
    partial = _builder.TakeoverContextBuilder(
        media_kinds={"image"}, image_captions={"m2": "狗"}
    )
    out2 = partial._apply_image_captions(
        {"relation_data": _rel("m1", "m2")}, "<cm_image/> <cm_image/>"
    )
    assert out2 == '<cm_image id="m1"/> <cm_image id="m2">狗</cm_image>'


def test_caption_lands_on_first_image_only():
    """落库目标必须是首图；空描述一律不落。

    守的静默失效（写侧，渲染侧看不出来）：
    - 多图时核心只回**一段合并描述**（它把整批图送给识图模型）。挂到第二张或每张
      都挂，就等于给每张图安上"这两张图分别是…"，界面上完全正常，只有对着原图
      才发现张冠李戴。
    - 空描述仍然落库，会存进一行"有描述但内容为空"，渲染层据此认为已有描述、
      不再给出无描述形态，模型失去取图触发点。
    """
    pick = _caption.pick_caption_target
    # 单图：挂这张
    assert pick(["m1"], "一只猫") == "m1"
    # 多图：只挂首图，不是最后一张、也不是每张
    assert pick(["m1", "m2", "m3"], "两张图分别是…") == "m1"
    # 空描述（含纯空白）：不落库
    assert pick(["m1"], "") == ""
    assert pick(["m1"], "   \n  ") == ""
    # 没有可用 id：不落库，也不能抛
    assert pick([], "一只猫") == ""
    assert pick(["", "  "], "一只猫") == ""
    # 首个 id 是空串时跳到下一个有效 id
    assert pick(["", "m2"], "一只猫") == "m2"
