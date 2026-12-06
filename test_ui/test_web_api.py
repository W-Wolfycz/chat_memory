from __future__ import annotations

import asyncio
import importlib
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch


if "astrbot.api" not in sys.modules:
    class _Logger:
        def debug(self, *args, **kwargs):
            pass

        info = debug
        warning = debug
        error = debug
        exception = debug

    astrbot = sys.modules.setdefault("astrbot", types.ModuleType("astrbot"))
    api = types.ModuleType("astrbot.api")
    api.logger = _Logger()
    astrbot.api = api
    sys.modules["astrbot.api"] = api


def load_module(*, body=None, args=None, headers=None):
    quart = types.ModuleType("quart")

    class Request:
        def __init__(self):
            self.args = args or {}
            self.headers = headers or {}

        async def get_json(self):
            return body

    quart.request = Request()
    sys.modules["quart"] = quart
    sys.modules.pop("chat_memory.ui.web_api", None)
    return importlib.import_module("chat_memory.ui.web_api")


class Repository:
    default_page_size = 50
    max_page_size = 200
    timezone = "Asia/Shanghai"

    def __init__(self, path="C:/AstrBot/chat_memory.db", fallback=True):
        self.db_path = Path(path)
        self.allow_immutable_fallback = fallback

    async def health(self):
        return {"healthy": True}

    async def overview(self):
        return {"summary": {"total_records": 2}}

    async def facets(self, filters):
        return {"filters": filters}

    async def query(self, payload):
        return {"payload": payload}

    async def tool_records(self, payload):
        return {"tool_payload": payload}

    async def record(self, record_id):
        return {"record": {"record_id": int(record_id)}}

    async def soft_delete_record(self, row_id, target="record"):
        return {"soft_delete": [row_id, target]}

    async def restore_record(self, row_id, target="record"):
        return {"restore": [row_id, target]}


class Context:
    def __init__(self):
        self.routes = []

    def register_web_api(self, path, handler, methods, description):
        self.routes.append((path, handler, methods, description))


class WebApiTestCase(unittest.TestCase):
    def tearDown(self):
        sys.modules.pop("chat_memory.ui.web_api", None)

    def test_media_endpoint(self):
        import base64 as b64
        import tempfile

        # 小节：base64 / thumb / raw 三种返回
        media_id = "ab" * 16
        payload = b"\x89PNG\r\nfake"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "202608").mkdir()
            (root / "202608" / f"{media_id}.png").write_bytes(payload)

            class MediaRepository(Repository):
                async def media_file(self, media_id):
                    return {
                        "media_id": media_id,
                        "kind": "image",
                        "file_name": f"{media_id}.png",
                        "ext": "png",
                        "mime_type": "image/png",
                        "size_bytes": len(payload),
                        "created_at": "2026-08-11 02:00:00",
                    }

            module = load_module(args={"as": "base64"})
            controller = module.ChatMemoryUiWebApi(
                Context(), MediaRepository(), media_root=root
            )
            response = asyncio.run(controller.media(media_id))
            self.assertTrue(response["success"])
            self.assertEqual(response["data"]["mime"], "image/png")
            self.assertEqual(b64.b64decode(response["data"]["data"]), payload)

            # as=thumb：无 PIL 时回退原图（成功返回，不报错）
            module_thumb = load_module(args={"as": "thumb"})
            controller_thumb = module_thumb.ChatMemoryUiWebApi(
                Context(), MediaRepository(), media_root=root
            )
            thumb = asyncio.run(controller_thumb.media(media_id))
            self.assertTrue(thumb["success"])
            self.assertEqual(thumb["data"]["kind"], "image")
            self.assertTrue(len(thumb["data"]["data"]) > 0)

            module2 = load_module(args={})
            controller2 = module2.ChatMemoryUiWebApi(
                Context(), MediaRepository(), media_root=root
            )
            response2 = asyncio.run(controller2.media(media_id))
            self.assertEqual(response2[1], 200)
            self.assertEqual(response2[0], payload)
            self.assertEqual(response2[2]["Content-Type"], "image/png")

        # 小节：video/voice 的 Range 分段请求（206）
        video_id = "cd" * 16
        video_payload = bytes(range(100))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "202608").mkdir()
            (root / "202608" / f"{video_id}.mp4").write_bytes(video_payload)

            class VideoRepository(Repository):
                async def media_file(self, media_id):
                    return {
                        "media_id": media_id,
                        "kind": "video",
                        "file_name": f"{media_id}.mp4",
                        "ext": "mp4",
                        "mime_type": "video/mp4",
                        "size_bytes": len(video_payload),
                        "created_at": "2026-08-11 02:00:00",
                    }

            module = load_module(headers={"Range": "bytes=10-29"})
            controller = module.ChatMemoryUiWebApi(
                Context(), VideoRepository(), media_root=root
            )
            # 大文件卡死根因回归：Range 分支必须只读请求区间，不能整读文件
            with patch.object(Path, "read_bytes",
                              side_effect=AssertionError("Range 不得整读文件")):
                response = asyncio.run(controller.media(video_id))
            self.assertEqual(response[1], 206)
            self.assertEqual(response[0], video_payload[10:30])
            self.assertEqual(response[2]["Content-Range"], "bytes 10-29/100")
            self.assertEqual(response[2]["Accept-Ranges"], "bytes")

            # 后缀范围 bytes=-N：取末尾 N 字节
            module_suffix = load_module(headers={"Range": "bytes=-20"})
            controller_suffix = module_suffix.ChatMemoryUiWebApi(
                Context(), VideoRepository(), media_root=root
            )
            suffix = asyncio.run(controller_suffix.media(video_id))
            self.assertEqual(suffix[1], 206)
            self.assertEqual(suffix[0], video_payload[-20:])
            self.assertEqual(suffix[2]["Content-Range"], "bytes 80-99/100")

            module_bad = load_module(headers={"Range": "bytes=999-"})
            controller_bad = module_bad.ChatMemoryUiWebApi(
                Context(), VideoRepository(), media_root=root
            )
            bad = asyncio.run(controller_bad.media(video_id))
            self.assertEqual(bad[1], 416)
            self.assertFalse(bad[0]["success"])
            self.assertEqual(bad[2]["Content-Range"], "bytes */100")

        # 小节：as=file_token（免鉴权单次令牌，不受 base64 16MB 上限约束）
        video_id = "cd" * 16
        video_payload = bytes(range(100))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "202608").mkdir()
            (root / "202608" / f"{video_id}.mp4").write_bytes(video_payload)

            class VideoRepository(Repository):
                async def media_file(self, media_id):
                    return {
                        "media_id": media_id,
                        "kind": "video",
                        "file_name": f"{media_id}.mp4",
                        "ext": "mp4",
                        "mime_type": "video/mp4",
                        "size_bytes": len(video_payload),
                        "created_at": "2026-08-11 02:00:00",
                    }

            # 无 astrbot.core（老版本）：501 降级
            sys.modules.pop("astrbot.core", None)
            module_none = load_module(args={"as": "file_token"})
            controller_none = module_none.ChatMemoryUiWebApi(
                Context(), VideoRepository(), media_root=root
            )
            response = asyncio.run(controller_none.media(video_id))
            self.assertEqual(response[1], 501)
            self.assertFalse(response[0]["success"])

            # 正常路径：注册令牌成功，返回免鉴权 file_url，且绝不整读文件
            core = types.ModuleType("astrbot.core")

            class FileTokenService:
                def __init__(self):
                    self.registered = []

                async def register_file(self, path, timeout=None):
                    self.registered.append((path, timeout))
                    return "tok-1234"

            core.file_token_service = FileTokenService()
            sys.modules["astrbot.core"] = core
            try:
                module = load_module(args={"as": "file_token"})
                controller = module.ChatMemoryUiWebApi(
                    Context(), VideoRepository(), media_root=root
                )
                # 大视频卡死根因回归：file_token 分支只嗅探编码，不能全量 read_bytes
                with patch.object(Path, "read_bytes",
                                  side_effect=AssertionError("file_token 不得整读文件")):
                    response = asyncio.run(controller.media(video_id))
                self.assertTrue(response["success"])
                self.assertEqual(response["data"]["file_url"], "/api/file/tok-1234")
                self.assertEqual(response["data"]["kind"], "video")
                self.assertEqual(response["data"]["size"], len(video_payload))
                self.assertEqual(response["data"]["codec"], "")
                self.assertEqual(len(core.file_token_service.registered), 1)
            finally:
                sys.modules.pop("astrbot.core", None)

            # 小节：_sniff_video_codec（只读前 512KB；moov 在尾部时返回空串）
            hvc = root / "202608" / "hvc.mp4"
            hvc.write_bytes(b"\x00" * 8 + b"ftyp" + b"\x00" * 16 + b"hvc1" + b"\x00" * 8)
            avc = root / "202608" / "avc.mp4"
            avc.write_bytes(b"\x00" * 8 + b"ftyp" + b"\x00" * 16 + b"avc1" + b"\x00" * 8)
            plain = root / "202608" / "plain.mp4"
            plain.write_bytes(bytes(range(64)))
            self.assertEqual(module._sniff_video_codec(hvc), "hevc")
            self.assertEqual(module._sniff_video_codec(avc), "avc1")
            self.assertEqual(module._sniff_video_codec(plain), "")

        # 小节：file 类 raw 下载带 attachment + filename*
        media_id = "ef" * 16
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "202608").mkdir()
            (root / "202608" / f"{media_id}.pdf").write_bytes(b"%PDF-fake")

            class FileRepository(Repository):
                async def media_file(self, media_id):
                    return {
                        "media_id": media_id,
                        "kind": "file",
                        "file_name": f"{media_id}.pdf",
                        "ext": "pdf",
                        "mime_type": "application/pdf",
                        "size_bytes": 9,
                        "created_at": "2026-08-11 02:00:00",
                    }

            module = load_module(args={})
            controller = module.ChatMemoryUiWebApi(
                Context(), FileRepository(), media_root=root
            )
            response = asyncio.run(controller.media(media_id))
            disposition = response[2]["Content-Disposition"]
            self.assertIn("attachment", disposition)
            self.assertIn(f"filename*=UTF-8''{media_id}.pdf", disposition)

        # 小节：未归档 → 400；无 media_root → 503
        media_id = "cd" * 16

        class EmptyRepository(Repository):
            async def media_file(self, media_id):
                raise ValueError("媒体未归档或已被清理")

        module = load_module(args={})
        controller = module.ChatMemoryUiWebApi(Context(), EmptyRepository())
        response = asyncio.run(controller.media(media_id))
        self.assertEqual(response[1], 400)
        self.assertFalse(response[0]["success"])

        class RowRepository(Repository):
            async def media_file(self, media_id):
                return {"media_id": media_id, "file_name": f"{media_id}.png",
                        "kind": "image", "mime_type": "image/png",
                        "size_bytes": 4, "created_at": "2026-08-11 02:00:00"}

        module2 = load_module(args={})
        controller2 = module2.ChatMemoryUiWebApi(Context(), RowRepository())
        response2 = asyncio.run(controller2.media(media_id))
        self.assertEqual(response2[1], 503)
        self.assertFalse(response2[0]["success"])

    def test_export_file_name_is_a_path_whitelist(self):
        """下载接口的文件名必须**当白名单校验**，不能直接拼进路径。

        守的静默失效（安全边界）：界面上一切正常，只有攻击者知道能用
        `../../etc/passwd` 读到任意文件。正向的"生成→下载"跑一遍就看见，不测。
        """
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            export_root = Path(tmp)
            module = load_module(body={})
            controller = module.ChatMemoryUiWebApi(
                Context(), Repository(), export_dir=export_root
            )

            # 路径穿越必须挡掉
            resp = asyncio.run(controller.export_file("../../etc/passwd"))
            self.assertEqual(resp[1], 400)

            # 名字合规但文件不存在 → 404（不是 500，也不泄露路径）
            resp2 = asyncio.run(
                controller.export_file("chat_memory_20200101_000000_abcdef.db")
            )
            self.assertEqual(resp2[1], 404)


    def test_group_names_degradation_is_reported(self):
        """守的静默失效：群名拿不到时界面回落显示群号，与"本来就没有群名"同形。

        端点必须把这三种情况分开：有名字 / 加载抛错 / 平台返回空表。
        全都回 ``{"groups": {}}`` 时，运维无法判断该去查平台连接还是群里没名字。
        """
        module = load_module()

        class FailingRepository(Repository):
            pass

        async def boom():
            raise RuntimeError("platform not connected")

        async def empty():
            return {}

        async def ok():
            return {"10001": "测试群"}

        async def offline():
            return {}

        # ① loader 抛错 → 带回降级码
        controller = module.ChatMemoryUiWebApi(
            Context(), FailingRepository(), group_names_loader=boom
        )
        failed = asyncio.run(controller.group_names())
        self.assertTrue(failed["success"])
        self.assertEqual(failed["data"]["groups"], {})
        self.assertEqual(failed["data"]["degraded"], "group_names_unavailable")
        self.assertIn("RuntimeError", failed["data"]["detail"])

        # ② 平台返回空表 → 也是降级，但与"抛错"区分开
        controller = module.ChatMemoryUiWebApi(
            Context(), FailingRepository(), group_names_loader=empty
        )
        empty_result = asyncio.run(controller.group_names())
        self.assertEqual(empty_result["data"]["degraded"], "group_names_empty")

        # ③ 正常：不得带降级码（否则每次进页面都弹提示）
        controller = module.ChatMemoryUiWebApi(
            Context(), FailingRepository(), group_names_loader=ok
        )
        good = asyncio.run(controller.group_names())
        self.assertEqual(good["data"]["groups"], {"10001": "测试群"})
        self.assertEqual(good["data"]["degraded"], "")

        # ④ 没接 loader（纯只读部署）：同样不得静默，标成不可用
        controller = module.ChatMemoryUiWebApi(Context(), FailingRepository())
        none_result = asyncio.run(controller.group_names())
        self.assertEqual(none_result["data"]["degraded"], "group_names_unwired")


if __name__ == "__main__":
    unittest.main()
