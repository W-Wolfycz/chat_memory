"""图片识图结果（caption）的留存与渲染。

## 为什么需要这一层

AstrBot 的核心只在「主模型不支持识图 + 配了识图 provider」时生成
``<image_caption>…</image_caption>``，并把它作为 ``TextPart`` 追加到
``req.extra_user_content_parts``。这个 TextPart **没有** ``mark_as_temp()``，
所以会随 ``run_context.messages`` 落进对话历史——但那份历史归 AstrBot 所有：

- CM 接管时会整体替换 ``req.contexts``，原生历史里的 caption 用不上；
- caption 只描述**那一轮**的图，CM 自己的历史里图片只有 id 和占位（无描述）。

所以 CM 需要在 ``on_llm_request`` 里读取本轮 caption，按 ``media_id`` 存进自己的库，
渲染历史时用上。

## 与「不额外调 LLM」的边界

本模块**只读取核心已经产出的 caption，从不自己发起 LLM 调用**。
核心没生成 caption 时，这里什么都不做（不留空行、不排队重试）。

## 数据形态

``chat_memory_media_archive`` 是图片的权威登记（``media_id`` → 文件路径）。
本表只存「这张图被描述成什么」，一对一挂在 ``media_id`` 上。
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Iterable

from astrbot.api import logger

# 核心注入的 caption 标记（与 AstrBot 的写入格式保持一致，见
# core/agent_media.py 的 caption_request_images）
_CAPTION_RE = re.compile(r"<image_caption>(.*?)</image_caption>", re.S)

MAX_CAPTION_CHARS = 4000

# 语义边界：优先在句读处收束，避免切出半句话
_CLIP_BOUNDARY = "。！？；\n.!?;"


def _clip_caption(text: str) -> str:
    """超长描述按语义边界收束，并留下可见的截断标记。

    硬切（``text[:MAX]``）会切出半句话且看不出被切过——数据静默切除。
    这里退到最近的句读处再补省略号，让"被截断"这件事本身可见。
    """
    if len(text) <= MAX_CAPTION_CHARS:
        return text
    head = text[:MAX_CAPTION_CHARS]
    cut = max(head.rfind(ch) for ch in _CLIP_BOUNDARY)
    if cut >= MAX_CAPTION_CHARS // 2:
        head = head[: cut + 1]
    logger.warning(
        "[ChatMemory][caption] 描述超过 %d 字，已按语义边界收束（%d → %d 字）",
        MAX_CAPTION_CHARS,
        len(text),
        len(head),
    )
    return f"{head}…（原文 {len(text)} 字，已截断）"


def extract_caption_text(parts: Iterable[Any]) -> str:
    """从 ``extra_user_content_parts`` 里取核心生成的 caption 正文（可能为空）。

    只认 ``<image_caption>`` 包裹的文本；兼容 ``TextPart`` 对象与裸 dict 两种形态
    （核心用前者，插件里有时是后者）。
    """
    texts: list[str] = []
    for part in parts or ():
        text = ""
        if isinstance(part, dict):
            text = str(part.get("text") or "")
        else:
            text = str(getattr(part, "text", "") or "")
        if not text:
            continue
        texts.extend(match.strip() for match in _CAPTION_RE.findall(text))
    caption = "\n".join(item for item in texts if item)
    return _clip_caption(caption)


def pick_caption_target(media_ids: Iterable[str], caption: str) -> str:
    """本轮该把 ``caption`` 挂到哪张图上；返回空串＝不该落库。

    规则一：**没有描述就不落库**。核心没给描述时存一行空 caption，等于告诉渲染层
    "这张图有描述但描述是空的"，反过来又会被当成有描述而不再取图——伪造内容。

    规则二：**多图只挂第一张**。核心把 ``req.image_urls`` 整批送识图、只回一段
    合并描述（``astr_main_agent._request_img_caption``）。把这一段写进每张图的
    ``media_id``，会让两张图都显示"这两张图分别是…"——描述与图对不上，而界面上
    看不出任何异常。挂在首图上是诚实的：其余图渲染成无描述，模型需要时自己取图。
    """
    text = str(caption or "").strip()
    if not text:
        return ""
    for media_id in media_ids or ():
        token = str(media_id or "").strip()
        if token:
            return token
    return ""


class CaptionStore:
    """``chat_memory_media_archive_caption`` 的读写门面。

    表由 ``ensure_table`` 惰性建立（``CREATE TABLE IF NOT EXISTS``），不参与
    合并存储的结构线版本——它只是归档表的一层附属信息，缺表时读路径返回空。
    """

    TABLE = "chat_memory_media_archive_caption"

    _DDL = (
        f"CREATE TABLE IF NOT EXISTS {TABLE} ("
        "  media_id   TEXT PRIMARY KEY,"
        "  caption    TEXT NOT NULL,"
        "  model      TEXT,"
        "  created_at DATETIME NOT NULL,"
        "  updated_at DATETIME NOT NULL"
        ")"
    )

    def __init__(self, session_factory=None) -> None:
        # 由 main 注入 DBManager 的 async session 工厂；测试里可传桩
        self._session_factory = session_factory
        self._table_ready = False

    async def _ensure(self, session) -> None:
        if self._table_ready:
            return
        from sqlalchemy import text

        await session.execute(text(self._DDL))
        self._table_ready = True

    async def save(
        self,
        media_id: str,
        caption: str,
        *,
        model: str = "",
        now: Any = None,
    ) -> bool:
        """写入/更新一条 caption。空 caption 直接拒绝（不存空行）。"""
        text_value = str(caption or "").strip()
        if not media_id or not text_value:
            return False
        if self._session_factory is None:
            logger.warning("[ChatMemory][caption] 未注入 session 工厂，跳过写入")
            return False
        from sqlalchemy import text

        # 调用方漏传 now 时自己补：列是 NOT NULL，None 会直接炸成
        # "图片描述留存失败"，把接口违约伪装成运行期故障。
        stamp = now or datetime.now(timezone.utc).replace(tzinfo=None)
        async with self._session_factory() as session:
            await self._ensure(session)
            await session.execute(
                text(
                    f"INSERT INTO {self.TABLE} "
                    "(media_id, caption, model, created_at, updated_at) "
                    "VALUES (:mid, :cap, :model, :now, :now) "
                    "ON CONFLICT (media_id) DO UPDATE SET "
                    "caption = excluded.caption, "
                    "model = excluded.model, "
                    "updated_at = excluded.updated_at"
                ),
                {"mid": media_id, "cap": text_value, "model": model or "", "now": stamp},
            )
            await session.commit()
        return True

    async def get(self, media_id: str) -> str:
        """取单条 caption；没有/读失败返回空串（调用方渲染成无描述的 ``<cm_image id="..."/>``）。"""
        if not media_id or self._session_factory is None:
            return ""
        result = await self.get_many([media_id])
        return result.get(media_id, "")

    async def get_many(self, media_ids: Iterable[str]) -> dict[str, str]:
        """批量取 caption（渲染一条消息时一次查完，避免 N+1）。"""
        wanted = [str(mid) for mid in dict.fromkeys(media_ids or []) if mid]
        if not wanted or self._session_factory is None:
            return {}
        from sqlalchemy import text

        placeholders = ", ".join(f":m{i}" for i in range(len(wanted)))
        params = {f"m{i}": mid for i, mid in enumerate(wanted)}
        try:
            async with self._session_factory() as session:
                await self._ensure(session)
                rows = await session.execute(
                    text(
                        f"SELECT media_id, caption FROM {self.TABLE} "
                        f"WHERE media_id IN ({placeholders})"
                    ),
                    params,
                )
                return {
                    str(row[0]): str(row[1] or "")
                    for row in rows.fetchall()
                    if str(row[1] or "").strip()
                }
        except Exception as exc:  # noqa: BLE001 - 表不存在/读失败只影响渲染质量
            logger.warning(
                "[ChatMemory][caption] 读取失败（历史图片按无描述渲染）: %s",
                type(exc).__name__,
            )
            return {}

    async def delete_many(self, media_ids: Iterable[str]) -> int:
        """媒体归档被清理时同步删除对应 caption（保留期/总量清理路径）。"""
        wanted = [str(mid) for mid in dict.fromkeys(media_ids or []) if mid]
        if not wanted or self._session_factory is None:
            return 0
        from sqlalchemy import text

        placeholders = ", ".join(f":m{i}" for i in range(len(wanted)))
        params = {f"m{i}": mid for i, mid in enumerate(wanted)}
        async with self._session_factory() as session:
            await self._ensure(session)
            result = await session.execute(
                text(
                    f"DELETE FROM {self.TABLE} WHERE media_id IN ({placeholders})"
                ),
                params,
            )
            await session.commit()
            return int(result.rowcount or 0)
