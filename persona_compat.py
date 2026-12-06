"""persona 解析的跨版本适配：按宿主版本选实现。

AstrBot 4.30 收窄了 ``PersonaManager.resolve_selected_persona``：

    4.29 及更早: (*, umo, conversation_persona_id, platform_name, provider_settings=None)
                  -> (persona_id, persona, force_applied_id, use_webchat)
    4.30+:       (*, umo, platform_name)
                  -> (persona_id, persona, use_webchat)

两套签名不兼容（旧调用在新版上 TypeError、旧解包在新版上 ValueError）。这里按
``astrbot.__version__`` 的主次版本号选实现，而不是靠异常回退——签名是错的就是错的，
没必要每次都先撞一次异常。

4.30 还把 session 级 persona 强制折进了 ``config_overrides``，``resolve`` 只返回配置侧
结果，对话级 persona 需要调用方自己补：只在"解析结果与对话 persona 不同"时覆盖，且
对话里记的 persona 已被删除时保持配置侧结果（不静默变成空人格）。
"""

from __future__ import annotations

import importlib.util
import sys
from typing import Any, Optional, Tuple

# 引入签名变更的版本
_PERSONA_API_REWRITE = (4, 30)
# 引入带乐观锁的对话事件存储（``astrbot.core.db.conversation``）的版本
_EVENT_STORE_INTRO = (4, 30)


def _host_version() -> Optional[Tuple[int, int]]:
    """宿主的主次版本号；**取不到返回 None**（由调用方决定走哪套签名）。

    只认 `sys.modules` 里已加载的 `astrbot` 包——**不 `import astrbot`**：插件运行时
    它一定已经在 `sys.modules` 里，而主动 import 在测试桩/脚手架下会拿到别的同名模块
    或直接失败，等于用"探测失败"冒充"版本很新"。
    """
    host = sys.modules.get("astrbot")
    raw = str(getattr(host, "__version__", "") or "") if host is not None else ""
    parts = raw.split(".")
    if not parts or not parts[0].isdigit():
        return None
    try:
        return int(parts[0]), int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
    except (ValueError, IndexError):
        return None


def _has_session_overrides() -> bool:
    """宿主是否带 4.30 引入的 `astrbot.core.session_overrides` 模块。

    版本号不可靠时（beta/dev 打错号、被改写）以这个结构性标志为准：该模块与
    persona 签名在同一次改动里引入，比字符串版本更能说明"这套 API 存在"。

    宿主包根本没加载时 `find_spec` 会抛 `ModuleNotFoundError`（不是返回 None），
    这里一并折成 `False`——"探测不到"不等于"新版本有它"。
    """
    if "astrbot.core.session_overrides" in sys.modules:
        return True
    try:
        return importlib.util.find_spec("astrbot.core.session_overrides") is not None
    except (ImportError, AttributeError, ValueError):
        return False


def _uses_new_persona_api() -> bool:
    """当前宿主是否需要新签名（4.30+）。

    判定顺序：① 版本号 >= 4.30 → 新签名；② 版本号 < 4.30 → 旧签名（版本号本身就
    说明问题，不去猜）；③ 版本号缺失 → 看有没有 `session_overrides` 这个结构性标志。
    """
    version = _host_version()
    if version is not None:
        return version >= _PERSONA_API_REWRITE
    return _has_session_overrides()


def has_event_store() -> bool:
    """宿主是否带 4.30 引入的对话事件存储（``astrbot.core.db.conversation``）。

    该模块提供 ``ConversationConflictError`` 与带乐观锁的 ``append``；有它就意味着
    "直接改写对话历史"是一次带版本校验的写入，写之前必须重新读取当前位置。

    判定顺序同 ``_uses_new_persona_api``：版本号 >= 4.30 → 有；< 4.30 → 没有；
    版本号缺失 → 看模块能不能找到。``find_spec`` 在宿主包未加载时抛异常，折成
    ``False``——"探测不到"不等于"新版本有它"。
    """
    version = _host_version()
    if version is not None:
        return version >= _EVENT_STORE_INTRO
    if "astrbot.core.db.conversation" in sys.modules:
        return True
    try:
        return importlib.util.find_spec("astrbot.core.db.conversation") is not None
    except (ImportError, AttributeError, ValueError):
        return False


def _lookup_persona(manager: Any, persona_id: str) -> Optional[Any]:
    """在宿主的 ``personas_v3`` 里按名字查人格对象；查不到返回 ``None``。"""
    personas = getattr(manager, "personas_v3", None)
    if not personas:
        return None
    return next(
        (item for item in personas if item.get("name") == persona_id),
        None,
    )


async def resolve_persona(
    manager: Any,
    *,
    umo: str,
    platform_name: str,
    conversation_persona_id: Optional[str] = None,
) -> Tuple[Optional[str], Optional[Any]]:
    """跨版本解析当前生效 persona，返回 ``(persona_id, persona_object)``。

    ``persona_id`` 可能是 ``None`` 或哨兵 ``"[%None]"``（显式无人格），由调用方决定
    如何映射到自己的"空"语义。
    """
    if not _uses_new_persona_api():
        result = await manager.resolve_selected_persona(
            umo=umo,
            conversation_persona_id=conversation_persona_id,
            platform_name=platform_name,
        )
        return result[0], result[1]

    result = await manager.resolve_selected_persona(
        umo=umo,
        platform_name=platform_name,
    )
    persona_id, persona = result[0], result[1]
    if not conversation_persona_id or persona_id == conversation_persona_id:
        return persona_id, persona
    matched = _lookup_persona(manager, conversation_persona_id)
    if matched is None:
        # 对话里记的 persona 已被删除：保持配置侧结果，不静默换成空
        return persona_id, persona
    return conversation_persona_id, matched


async def resolve_persona_id(
    manager: Any,
    *,
    umo: str,
    platform_name: str,
    conversation_persona_id: Optional[str] = None,
) -> str:
    """``resolve_persona`` 的 id-only 便利包装：``None``/``"[%None]"`` → 空串。

    CM 侧把空串当作"不做 persona 过滤"，所以这里把哨兵统一折成空串。
    """
    persona_id, _ = await resolve_persona(
        manager,
        umo=umo,
        platform_name=platform_name,
        conversation_persona_id=conversation_persona_id,
    )
    resolved = str(persona_id or "").strip()
    return "" if resolved == "[%None]" else resolved
