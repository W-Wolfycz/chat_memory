"""cache 友好窗口的纯逻辑：块对齐、锚点缓存、轮首对齐。

这些错误都属于「跑一遍看不出来」：保留比例悄悄低于配置、锚点悄悄漂移导致
前缀缓存失效、窗口从半轮开始 —— 都不会抛异常，只会让成本变高或回答质量变差。
"""

import pathlib
import sys
import types

PLUGIN_DIR = pathlib.Path(__file__).resolve().parent.parent
PKG = "chat_memory"
if PKG not in sys.modules:
    pkg = types.ModuleType(PKG)
    pkg.__path__ = [str(PLUGIN_DIR)]
    sys.modules[PKG] = pkg

mod = types.ModuleType(f"{PKG}.context_window")
sys.modules[f"{PKG}.context_window"] = mod
exec(compile((PLUGIN_DIR / "context_window.py").read_text(encoding="utf-8"),
             "context_window.py", "exec"), mod.__dict__)
setattr(sys.modules[PKG], "context_window", mod)


def _rows(coords, session_id="s1"):
    """构造最小行：交替 user / assistant，同轮 assistant 与 user 共享 turn_id。

    每行都带 ``session_id`` 与 ``created_at``——锚点是 per-session 的
    ``(created_at, seq)`` 三元组，缺这两个字段就记不下锚点。
    """
    out = []
    for index, coord in enumerate(coords):
        role = "user" if index % 2 == 0 else "assistant"
        out.append({
            "record_id": coord,
            "role": role,
            "turn_id": f"t{index // 2}",
            "session_id": session_id,
            "created_at": f"2026-08-10 00:00:{coord % 60:02d}.{coord:06d}",
        })
    return out


def test_cross_session_keeps_every_session():
    """守的静默失效（线上事故）：跨会话池里窗口锚点必须**每会话各记一份**。

    历史事故：锚点只存一个会话内 ``seq``。``seq`` 各会话各从 1 数起（实测私聊到
    48、群聊到 11710），一旦锚点落到活跃群的中段，`seq >= anchor` 就把量级小的
    会话整体过滤掉——私聊自己的历史一条不剩、只剩其他会话，页面与日志无异常。

    修法：锚点是 ``{session_id: (created_at, seq)}``，每个会话记自己的下界。
    """
    # 跨会话**不再**停用块对齐（否则缓存收益全丢）
    assert mod.window_disabled_reason(30, 80) == ""

    store = mod.AnchorStore()
    key = "k"
    plan = mod.plan_window(total=10, retain_pct=80, store=store, key=key)
    assert plan.enabled and plan.low == 8

    # 两个会话混排：群聊 seq 大、私聊 seq 小（模拟真实量级差）
    rows = [
        {"record_id": 9001, "role": "user", "turn_id": "g1", "session_id": "group",
         "created_at": "2026-08-10 01:00:00"},
        {"record_id": 11, "role": "user", "turn_id": "p1", "session_id": "priv",
         "created_at": "2026-08-10 01:00:01"},
        {"record_id": 9002, "role": "user", "turn_id": "g2", "session_id": "group",
         "created_at": "2026-08-10 01:00:02"},
        {"record_id": 12, "role": "user", "turn_id": "p2", "session_id": "priv",
         "created_at": "2026-08-10 01:00:03"},
        {"record_id": 9003, "role": "user", "turn_id": "g3", "session_id": "group",
         "created_at": "2026-08-10 01:00:04"},
        {"record_id": 9004, "role": "user", "turn_id": "g4", "session_id": "group",
         "created_at": "2026-08-10 01:00:05"},
        {"record_id": 9005, "role": "user", "turn_id": "g5", "session_id": "group",
         "created_at": "2026-08-10 01:00:06"},
        {"record_id": 9006, "role": "user", "turn_id": "g6", "session_id": "group",
         "created_at": "2026-08-10 01:00:07"},
        {"record_id": 9007, "role": "user", "turn_id": "g7", "session_id": "group",
         "created_at": "2026-08-10 01:00:08"},
        {"record_id": 9008, "role": "user", "turn_id": "g8", "session_id": "group",
         "created_at": "2026-08-10 01:00:09"},
        {"record_id": 9009, "role": "user", "turn_id": "g9", "session_id": "group",
         "created_at": "2026-08-10 01:00:10"},
    ]
    kept = mod.advance_anchor(plan=plan, store=store, key=key, rows=rows)
    anchors = store.get(key)
    assert set(anchors) == {"group", "priv"}, f"锚点必须覆盖每个会话: {anchors}"
    # 11 条裁到 8 条 → 保留 rows[3:]；私聊在保留部分里的最早一条是 seq=12
    assert anchors["priv"] == ("2026-08-10 01:00:03", 12), anchors["priv"]
    assert anchors["group"] == ("2026-08-10 01:00:04", 9003), anchors["group"]
    # 关键：私聊的锚点 seq 远小于群聊，用单一下界（旧实现）就会把私聊砍光
    assert anchors["priv"][1] < anchors["group"][1]


def test_anchor_stable_inside_block():
    """块对齐的三个前提加核心不变量：取整方向、何时该停用、块内锚点不动。

    守的静默失效：
    - **向下取整**让实际保留率低于配置（T=33、R=80 → 26 轮只有 78.8%），用户以为
      配了 80% 却在多付重建成本；
    - **该停用却不停用**（R=100、窗口过小、触到取数硬上限）时，块对齐退化成
      "每条消息都移动锚点"，用户以为开着优化、实际收益为零，日志只有一句 WARNING；
    - **块内锚点漂移**是最核心的一条：每来一条消息前缀就变一次，缓存命中率归零，
      而功能看起来完全正常。
    """
    # 取整方向：向上取整，且夹在 [1, total]
    assert mod.block_low(33, 80) == 27      # 26.4 → 27，不是 26
    assert mod.block_low(30, 80) == 24      # 整数不跳
    assert mod.block_low(100, 90) == 90
    assert mod.block_low(1, 80) == 1        # 不会小于 1
    assert mod.block_low(10, 100) == 10     # 不超过 total

    # 该停用的三种情形都要给出原因（不能静默按周期 1 跑）
    assert "retain_ratio=100" in mod.window_disabled_reason(30, 100)
    assert mod.window_disabled_reason(2, 80) != ""        # low == total，周期 1
    assert mod.window_disabled_reason(30, 80) == ""       # 正常可用
    assert "取数硬上限" in mod.window_disabled_reason(1000, 80)
    plan_off = mod.plan_window(total=30, retain_pct=100,
                               store=mod.AnchorStore(), key="k")
    assert plan_off.enabled is False and plan_off.reason

    store = mod.AnchorStore()
    key = "k"
    plan = mod.plan_window(total=10, retain_pct=80, store=store, key=key)
    assert plan.enabled and plan.low == 8

    # 第一次：11 条 → 超限，裁到 8，锚点 = 第 4 条
    rows = _rows(range(1, 12))
    kept = mod.advance_anchor(plan=plan, store=store, key=key, rows=rows)
    assert plan.low <= len(kept) <= plan.total, len(kept)
    anchor = store.get(key)
    assert anchor == {"s1": (kept[0]["created_at"], kept[0]["record_id"])}, anchor

    # 块内再加两条（9 条、10 条 ≤ 上限）：锚点必须一动不动
    for extra in (11, 12):
        plan2 = mod.plan_window(total=10, retain_pct=80, store=store, key=key)
        assert plan2.anchor == anchor, "块内锚点漂移了"
        kept2 = mod.advance_anchor(plan=plan2, store=store, key=key,
                                   rows=_rows(range(kept[0]["record_id"], extra + 1)))
        assert kept2[0]["record_id"] == kept[0]["record_id"]
        assert plan2.advanced is False, "块内不该跳块"

    # 第 11 条（> total）才跳块，锚点前移一块
    plan3 = mod.plan_window(total=10, retain_pct=80, store=store, key=key)
    kept3 = mod.advance_anchor(plan=plan3, store=store, key=key,
                               rows=_rows(range(kept[0]["record_id"], 14)))
    assert plan3.advanced is True
    assert kept3[0]["record_id"] != kept[0]["record_id"]
    # 裁到 low 后可能因轮首对齐多带几条，但不越过上限
    assert plan3.low <= len(kept3) <= plan3.total


def test_advance_aligns_to_turn_head():
    """守的静默失效：裁到 low 条时若落在 assistant 段中间，上下文会从「半轮」
    开始——用户问了一句，模型只看到后半句回答。必须前移到该轮 user。

    首次起算（还没有锚点、窗口未超限）也要对齐：新会话由 bot 主动开场时首行是
    某轮的第 N 段 assistant，锚点若落在它上面，之后每轮都从半轮开始。
    """
    # --- 首次起算：首行是 assistant 段 → 锚点落到紧接着的 user ---
    store_f = mod.AnchorStore()
    plan_f = mod.plan_window(total=30, retain_pct=80, store=store_f, key="kf")
    mod.advance_anchor(plan=plan_f, store=store_f, key="kf", rows=[
        {"record_id": 11, "role": "assistant", "turn_id": "proactive1",
         "session_id": "s1", "created_at": "2026-08-10 00:00:11"},
        {"record_id": 12, "role": "user", "turn_id": "t1",
         "session_id": "s1", "created_at": "2026-08-10 00:00:12"},
        {"record_id": 13, "role": "assistant", "turn_id": "t1",
         "session_id": "s1", "created_at": "2026-08-10 00:00:13"},
    ])
    assert store_f.get("kf") == {"s1": ("2026-08-10 00:00:12", 12)}, (
        "锚点应落在首条 user 上，不能落在 assistant 段"
    )
    # 首行本来就是 user 时不动
    store_u = mod.AnchorStore()
    plan_u = mod.plan_window(total=30, retain_pct=80, store=store_u, key="ku")
    mod.advance_anchor(plan=plan_u, store=store_u, key="ku", rows=[
        {"record_id": 21, "role": "user", "turn_id": "t2",
         "session_id": "s1", "created_at": "2026-08-10 00:00:21"},
        {"record_id": 22, "role": "assistant", "turn_id": "t2",
         "session_id": "s1", "created_at": "2026-08-10 00:00:22"},
    ])
    assert store_u.get("ku") == {"s1": ("2026-08-10 00:00:21", 21)}

    # --- 裁剪点落在半轮中间 → 前移到该轮 user ---
    store = mod.AnchorStore()
    key = "k"
    plan = mod.plan_window(total=6, retain_pct=83, store=store, key=key)  # low = 5
    assert plan.low == 5

    # 构造：第 8 条是 assistant 的第 2 段，low=5 → cut 落在它上面
    rows = [
        {"record_id": 1, "role": "user", "turn_id": "a"},
        {"record_id": 2, "role": "assistant", "turn_id": "a"},
        {"record_id": 3, "role": "user", "turn_id": "b"},
        {"record_id": 4, "role": "assistant", "turn_id": "b"},
        {"record_id": 5, "role": "user", "turn_id": "c"},
        {"record_id": 6, "role": "assistant", "turn_id": "c"},
        {"record_id": 7, "role": "user", "turn_id": "d"},
        {"record_id": 8, "role": "assistant", "turn_id": "d"},
        {"record_id": 9, "role": "assistant", "turn_id": "d"},
    ]
    kept = mod.advance_anchor(plan=plan, store=store, key=key, rows=rows)
    # cut = 9-5 = 4 → rows[4] 是 user（turn c），本身对齐，锚点 5
    assert kept[0]["record_id"] == 5
    assert len(kept) == 5

    # 换一组：cut 正好落在某轮的**第 2 段 assistant** 上 → 必须前移到该轮 user
    store2 = mod.AnchorStore()
    plan2 = mod.plan_window(total=6, retain_pct=67, store=store2, key="k2")  # low = 5
    rows2 = [
        {"record_id": 1, "role": "user", "turn_id": "a"},
        {"record_id": 2, "role": "assistant", "turn_id": "a"},
        {"record_id": 3, "role": "user", "turn_id": "b"},
        {"record_id": 4, "role": "assistant", "turn_id": "b"},
        {"record_id": 5, "role": "assistant", "turn_id": "b"},   # b 的第 2 段
        {"record_id": 6, "role": "user", "turn_id": "c"},
        {"record_id": 7, "role": "assistant", "turn_id": "c"},
    ]
    # cut = 7-5 = 2（rows[2] 是 user(b)），人为把裁剪点挪到 rows[3] 来验证对齐
    plan2.low = 4                       # 让 cut = 3 → 落在 assistant(b)
    kept2 = mod.advance_anchor(plan=plan2, store=store2, key="k2", rows=rows2)
    assert kept2[0]["role"] == "user", "切到了 assistant 段中间"
    assert kept2[0]["record_id"] == 3   # 前移到 b 轮的 user

    # 前移整轮会超过上限时退回（配置上限优先，宁可切轮）
    store3 = mod.AnchorStore()
    plan3 = mod.plan_window(total=4, retain_pct=25, store=store3, key="k3")  # low=1
    plan3.low = 4                        # cut = 6-4 = 2 → rows[2] 是 assistant(a)
    rows3 = [
        {"record_id": 1, "role": "user", "turn_id": "a"},
        {"record_id": 2, "role": "assistant", "turn_id": "a"},
        {"record_id": 3, "role": "assistant", "turn_id": "a"},   # cut 落在这里
        {"record_id": 4, "role": "assistant", "turn_id": "a"},
        {"record_id": 5, "role": "assistant", "turn_id": "a"},
        {"record_id": 6, "role": "assistant", "turn_id": "a"},
    ]
    kept3 = mod.advance_anchor(plan=plan3, store=store3, key="k3", rows=rows3)
    # 轮首在 idx0，前移后 6 条 > total(4) → 退回未对齐位置（接受切轮）
    assert kept3[0]["record_id"] == 3
    assert kept3[0]["role"] == "assistant"
