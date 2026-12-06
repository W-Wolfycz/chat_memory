"""窗口锚点的 SQL 层：per-session 下界必须真的按会话各取各的。

守的静默失效（线上事故）：窗口锚点曾是一个会话内 ``seq``，跨会话池里拿它当全局
下界会砍掉 seq 量级小的会话——**私聊上下文里一条自己的历史都没有、只剩活跃群的
内容**，而页面、日志、返回条数全都"看起来正常"（正好等于配置的窗口大小）。

这里直接跑 ``shadow_read._filter_conditions`` 拼出来的真实 WHERE 片段（原生
sqlite3，不经过 SQLAlchemy）：条件拼错、参数名撞车、或退回单一下界，都会立刻
表现为"某个会话行数归零"。

用原生 sqlite3 而不是建 ASGI session 的原因：``test_takeover.py`` 在模块级把
``sqlalchemy`` 换成了桩对象（它只测纯逻辑），同进程里拿不到真引擎。
"""

from __future__ import annotations

import asyncio
import sqlite3
import sys
import tempfile
import types
import unittest
from pathlib import Path

# 单测不装 astrbot：只给 shadow_read 需要的 logger 占位。
if "astrbot.api" not in sys.modules:
    class _Logger:
        def debug(self, *a, **k):
            pass

        info = warning = error = exception = debug

    _ab = sys.modules.setdefault("astrbot", types.ModuleType("astrbot"))
    _api = types.ModuleType("astrbot.api")
    _api.logger = _Logger()
    _ab.api = _api
    sys.modules["astrbot.api"] = _api

PLUGIN_DIR = Path(__file__).resolve().parent.parent
# 必须**先**把插件父目录加进 sys.path，再 import 插件包：原来这行写在 import 之后，
# 于是从插件目录内跑 `pytest test` 会直接 collection error（只有从工作区根跑才通）。
sys.path.insert(0, str(PLUGIN_DIR.parent))

from chat_memory import shadow_read  # noqa: E402

DDL = """
CREATE TABLE chat_memory_messages (
    msg_uid TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, seq INTEGER NOT NULL,
    platform_name TEXT NOT NULL, message_type TEXT NOT NULL, session_id TEXT NOT NULL,
    sender_id TEXT NOT NULL, sender_nickname TEXT NOT NULL DEFAULT '',
    platform_timestamp INTEGER NOT NULL, content TEXT NOT NULL DEFAULT '',
    content_kind TEXT NOT NULL DEFAULT '[]', relation_data TEXT, recalled_at DATETIME,
    deleted_at DATETIME, platform_seq INTEGER, created_at DATETIME NOT NULL);
CREATE TABLE chat_memory_message_bots (
    id INTEGER PRIMARY KEY AUTOINCREMENT, msg_uid TEXT NOT NULL,
    platform_id TEXT NOT NULL, self_id TEXT NOT NULL DEFAULT '',
    conversation_id TEXT NOT NULL, umo TEXT NOT NULL, role TEXT NOT NULL,
    platform_message_id TEXT, turn_id TEXT, llm_status TEXT NOT NULL DEFAULT '',
    send_status TEXT NOT NULL DEFAULT '', persona_id TEXT, target_id TEXT,
    raw_timestamp INTEGER, created_at DATETIME NOT NULL,
    UNIQUE (msg_uid, platform_id, self_id, conversation_id));
"""


def _make_db(path: Path) -> None:
    """两个会话、seq 量级故意差很多（模拟生产：私聊 1..n、群聊 数千起）。"""
    con = sqlite3.connect(path)
    con.executescript(DDL)
    messages, bots = [], []
    # 群聊：20 条，seq 9000..9019，01:00:00 起每 10 秒一条
    for i in range(20):
        uid = f"p:g{i}"
        ts = f"2026-08-10 01:{i // 6:02d}:{i % 6 * 10:02d}"
        messages.append((uid, uid, 9000 + i, "aiocqhttp", "GroupMessage", "g1",
                         "u1", "U", 1700000000 + i, f"g{i}", '["text"]',
                         None, None, None, None, ts))
        # 14 列：msg_uid, platform_id, self_id, conversation_id, umo, role,
        # platform_message_id, turn_id, llm_status, send_status, persona_id,
        # target_id, raw_timestamp, created_at
        bots.append((uid, "BOT1", "bot", "cid-g", "BOT1:GroupMessage:g1", "user",
                     None, f"tg{i}", "llm_success", "", None, None, 0, ts))
    # 私聊：6 条，seq 1..6，时间夹在群聊之间（01:00:05 / 15 / 25 / 35 / 45 / 55）
    for i in range(6):
        uid = f"p:p{i}"
        ts = f"2026-08-10 01:00:{5 + i * 10:02d}"
        messages.append((uid, uid, 1 + i, "aiocqhttp", "FriendMessage", "u1",
                         "u1", "U", 1700000000 + i, f"p{i}", '["text"]',
                         None, None, None, None, ts))
        bots.append((uid, "BOT1", "bot", "cid-p", "BOT1:FriendMessage:u1", "user",
                     None, f"tp{i}", "llm_success", "", None, None, 0, ts))
    con.executemany(
        "INSERT INTO chat_memory_messages (msg_uid, fingerprint, seq, platform_name, "
        "message_type, session_id, sender_id, sender_nickname, platform_timestamp, "
        "content, content_kind, relation_data, recalled_at, deleted_at, platform_seq, "
        "created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", messages)
    con.executemany(
        "INSERT INTO chat_memory_message_bots (msg_uid, platform_id, self_id, "
        "conversation_id, umo, role, platform_message_id, turn_id, llm_status, "
        "send_status, persona_id, target_id, raw_timestamp, created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", bots)
    con.commit()
    con.close()


def _query(con: sqlite3.Connection, *, after_anchors=None):
    """用生产代码拼 WHERE，再手工套在同一份投影上（与 shadow_read 的 SELECT 等价）。"""
    conditions, params, expanding = shadow_read._filter_conditions(
        statuses=None,
        include_kinds=None,
        all_match=False,
        role_filter=None,
        persona_id=None,
        filter_by_persona=False,
        exclude_turn_id=None,
        skip_recalled=True,
        since=None,
        until=None,
        after_id=None,
        after_seq=None,
        after_anchors=after_anchors,
    )
    where = " AND ".join(conditions)
    # 与 shadow_read 一致：WHERE 施加在**单表投影**（生产里是 `view` CTE）上，
    # 裸列名 session_id / created_at / seq 都来自那一层。
    sql = (
        "SELECT v.seq AS record_id, v.session_id AS session_id, "
        "v.created_at AS created_at, v.role AS role FROM ("
        "  SELECT m.msg_uid AS msg_uid, m.seq AS seq, m.session_id AS session_id, "
        "         m.created_at AS created_at, m.recalled_at AS recalled_at, "
        "         m.deleted_at AS deleted_at, p.role AS role, "
        "         p.llm_status AS llm_status, p.persona_id AS persona_id, "
        "         p.turn_id AS turn_id, p.platform_id AS platform_id "
        "  FROM chat_memory_message_bots p "
        "  JOIN chat_memory_messages m ON m.msg_uid = p.msg_uid"
        ") AS v "
        f"WHERE {where} AND v.platform_id = :uid_pid "
        "ORDER BY v.created_at ASC, v.seq ASC"
    )
    assert not expanding, "本用例不该用到 expanding 参数"
    return con.execute(sql, {**params, "uid_pid": "BOT1"}).fetchall()


class AnchorSqlTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "cm.db"
        _make_db(self.db_path)
        self.con = sqlite3.connect(self.db_path)

    def tearDown(self):
        self.con.close()
        self._tmp.cleanup()

    def test_per_session_anchor_keeps_each_session(self):
        """核心断言：每个会话各自从自己的下界开始，互不影响。"""
        anchors = {
            "g1": ("2026-08-10 01:01:30", 9010),   # 群聊从第 10 条起
            "u1": ("2026-08-10 01:00:25", 3),      # 私聊从第 3 条起
        }
        rows = _query(self.con, after_anchors=anchors)
        by_session: dict[str, list[int]] = {}
        for row in rows:
            by_session.setdefault(row[1], []).append(row[0])

        self.assertEqual(sorted(by_session.get("g1", [])), list(range(9010, 9020)),
                         "群聊应从自己的下界 9010 起、保留 10 条")
        self.assertEqual(sorted(by_session.get("u1", [])), [3, 4, 5, 6],
                         "私聊应从自己的下界 3 起（不能因为群聊 seq 大就整段消失）")

    def test_missing_session_anchor_is_not_filtered_out(self):
        """只给一个会话的锚点时，另一个会话必须照常可见。

        守的是"池子里冒出还没记过锚点的会话"——若被 OR 组排除掉，等于静默拉黑。
        """
        rows = _query(self.con, after_anchors={"g1": ("2026-08-10 01:01:30", 9010)})
        sessions = {row[1] for row in rows}
        self.assertIn("u1", sessions, "没有锚点的会话必须照常可见")
        self.assertEqual(
            sorted(r[0] for r in rows if r[1] == "u1"), [1, 2, 3, 4, 5, 6])

    def test_created_at_tiebreak_beats_seq_only(self):
        """同一会话内 created_at 相同的两行靠 seq 破平，不能重复也不能漏。

        把 p3（seq=4，01:00:35）和 p4 的时间改成同一秒，锚点落在 (那一秒, seq=4)
        上：p4（seq=5）必须被包含，p3 自己也在（>= 含端点）。只按 created_at 比较
        会把两者一起吞掉或一起放出，seq 破平才给出确定答案。
        """
        self.con.execute(
            "UPDATE chat_memory_messages SET created_at = '2026-08-10 01:00:35' "
            "WHERE msg_uid = 'p:p4'"
        )
        self.con.commit()
        rows = _query(self.con, after_anchors={"u1": ("2026-08-10 01:00:35", 4)})
        seqs = sorted(r[0] for r in rows if r[1] == "u1")
        self.assertEqual(seqs, [4, 5, 6], "同秒时必须用 seq 破平，含端点")



if __name__ == "__main__":
    unittest.main()
