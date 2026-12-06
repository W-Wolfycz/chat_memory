"""模型按需取回历史图片的工具（默认关闭）。

## 为什么需要

CM 把历史图片渲染成 ``<cm_image id="...">描述</cm_image>``，但**图片本体
不在上下文里**——AstrBot 原生 history 只带一串会失效的临时路径（实测 13/13 已不存在），
而 CM 归档里才是真文件。模型想知道"那张图到底什么样"，只能靠一个取图入口。

## 怎么让模型真的看到图

AstrBot 自带完整链路（4.29.4 实测）：工具返回 ``mcp.types.CallToolResult`` 且其中含
``mcp.types.ImageContent`` 时——

- ``tool_loop_agent_runner.py:1310-1327`` 调 ``tool_image_cache.save_image()`` 缓存；
- 同一处产出文本 ``Image returned and cached at path='…'``；
- ``:1109-1139`` 追加一条 ``role="user"`` 消息，内含 ``ImageURLPart``（data URL）。

于是**下一轮请求里模型就能看到这张图**。官方 ``FileReadTool``（``file_read_utils.py:779``）
就是这么返回图片的，这里照抄它的形状。

## 安全边界

- 只按 ``media_id`` 查 CM 自己的归档表，**不接受任意路径**——避免模型被诱导读本机文件；
- ``media_id`` 必须是既有归档行，查不到直接返回错误文本（不静默返回空）；
- 默认关闭：开启后会多消耗 token（每张图约 1000–2200），由用户显式打开。
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from astrbot.api import logger

try:  # 工具基类在 4.29/4.30 都在 astrbot.core.agent.tool
    from astrbot.core.agent.tool import FunctionTool, ToolExecResult
except ImportError:  # 单测环境不装 astrbot.core
    FunctionTool = object  # type: ignore[assignment,misc]
    ToolExecResult = Any  # type: ignore[misc,assignment]

# 单张图的大小上限：与图片 Provider 的常规上限一致（超过就不再读进来）
MAX_IMAGE_BYTES = 16 * 1024 * 1024


@dataclass
class MediaArchiveLookup:
    """按 ``media_id`` 在 CM 归档表里定位真实文件。

    与 ``MediaArchiver`` 共用同一套路径规则（``media/<YYYYMM>/<file_name>``），
    但只做读取，不碰归档/清理逻辑。
    """

    async_session: Any
    media_dir: Path
    table: str = "chat_memory_media_archive"

    async def resolve(self, media_id: str) -> Optional[Path]:
        """``media_id`` → 文件路径；查不到归档行或文件已不在返回 ``None``。

        「查不到」多半是正常情况（媒体已被保留期清理、或 id 本来就错），所以不告警；
        但**归档行字段坏掉**和**月份格式坏掉**是真异常——那时路径永远拼不对、工具
        对全库取图都落空，日志里看不出任何东西。这两种情况记 WARNING。
        """
        from sqlalchemy import text

        if not media_id:
            return None
        async with self.async_session() as session:
            row = (
                await session.execute(
                    text(
                        f"SELECT file_name, created_at FROM {self.table} "
                        "WHERE media_id = :mid"
                    ),
                    {"mid": media_id},
                )
            ).first()
        if row is None:
            return None
        file_name = str(row[0] or "")
        created_at = row[1]
        if not file_name or created_at is None:
            logger.warning(
                "[ChatMemory] 归档行字段不完整（media_id=%s, 有文件名=%s, 有时间=%s），"
                "该图永远取不回来",
                media_id,
                bool(file_name),
                created_at is not None,
            )
            return None
        month = str(created_at)[:7].replace("-", "")
        if len(month) != 6 or not month.isdigit():
            logger.warning(
                "[ChatMemory] 归档行 created_at 无法解析成月份（%r, media_id=%s），"
                "该图永远取不回来",
                created_at,
                media_id,
            )
            return None
        path = self.media_dir / month / file_name
        return path if path.is_file() else None


@dataclass
class ViewImageTool(FunctionTool):  # type: ignore[misc]
    """按 ``media_id`` 取回 CM 归档中的图片，交给模型自己看。"""

    name: str = "cm_view_image"
    description: str = (
        "Load one archived image by its id so you can actually see it. Media tags look "
        "like <cm_image id=\"...\">description</cm_image>; pass that id verbatim. "
        "Call it only when the image is relevant to what the user is asking and the "
        "description is missing or not enough to answer — not for every tag without a "
        "description, and not to browse history. "
        "This only works if you can actually see images: if you cannot, calling it "
        "will not show you the image, so tell the user you cannot view it instead of "
        "guessing what it shows."
    )
    parameters: dict = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "media_id": {
                    "type": "string",
                    "description": (
                        "The id from a <cm_image id=\"...\"> tag in the conversation."
                    ),
                }
            },
            "required": ["media_id"],
        }
    )
    # 由插件在注入时填入（dataclass 字段，避免全局可变状态）
    lookup: Optional[MediaArchiveLookup] = None

    async def call(
        self, context: Any, media_id: str, **_kwargs: Any
    ) -> ToolExecResult:
        lookup = self.lookup
        if lookup is None:
            return "Error: image archive is not available."
        try:
            path = await lookup.resolve(str(media_id or "").strip())
        except Exception as exc:  # noqa: BLE001 - 工具失败要如实回报给模型
            logger.warning(
                "[ChatMemory][view_image] 归档查询失败: %s", type(exc).__name__
            )
            return f"Error: image lookup failed ({type(exc).__name__})."
        if path is None:
            # 不静默返回空：模型需要知道"这张图取不到"，才能向用户要重发
            return (
                f"Error: no archived image with id '{media_id}'. "
                "It may have been cleaned up by the retention policy."
            )
        try:
            size = path.stat().st_size
            if size > MAX_IMAGE_BYTES:
                return (
                    f"Error: image is too large to load ({size} bytes)."
                )
            data = base64.b64encode(path.read_bytes()).decode()
        except OSError as exc:
            logger.warning(
                "[ChatMemory][view_image] 读取失败: %s", type(exc).__name__
            )
            return f"Error: cannot read archived image ({type(exc).__name__})."
        mime = _mime_of(path)
        return _image_result(data, mime)


def _mime_of(path: Path) -> str:
    suffix = path.suffix.lower()
    return {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".gif": "image/gif",
        ".webp": "image/webp",
        ".bmp": "image/bmp",
    }.get(suffix, "image/jpeg")


def _image_result(data: str, mime: str) -> Any:
    """构造含 ``ImageContent`` 的 ``CallToolResult``（AstrBot 据此让模型看到图）。"""
    import mcp.types as mcp_types

    return mcp_types.CallToolResult(
        content=[
            mcp_types.ImageContent(type="image", data=data, mimeType=mime)
        ]
    )


def build_view_image_tool(
    lookup: Optional[MediaArchiveLookup],
) -> Optional["ViewImageTool"]:
    """构造工具实例；没有可用的归档查询器时返回 ``None``（调用方跳过注入）。"""
    if lookup is None or FunctionTool is object:
        return None
    try:
        return ViewImageTool(lookup=lookup)
    except Exception as exc:  # noqa: BLE001 - 基类签名变化时降级为不注入
        logger.warning(
            "[ChatMemory][view_image] 工具构造失败（本次不注入）: %s",
            type(exc).__name__,
        )
        return None
