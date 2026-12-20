# -*- coding: utf-8 -*-
"""B19 探针：首扫状态快照（state_cache）的等价性与降级路径。

不依赖 pytest，直接 `python island_qt/_probe_b19.py`。全部数据走临时目录，不碰真实
~/.workbuddy，也不往仓库外写任何文件。

核心命题只有一句：**恢复快照后 scan_once() 的 summary 与冷扫逐字段相等**；凡是
「无法确认快照仍然可信」的情况，都必须整份丢弃、退回冷扫，而不是猜。

    1. 无变化：恢复 == 冷扫（含 quota / active / files，流速归零）
    2. 追加新行：恢复 == 冷扫（只读新增字节）
    3. 末尾残行（半行）：恢复后补齐 == 冷扫
    4. 文件被截断 / 重写变短 → 快照作废
    5. 原地重写（长度不变、内容变了）→ 指纹不符，快照作废
    6. 文件被删除 → 快照作废；保存时遇到已删文件直接不写
    7. 损坏 / 版本不符 / root 不符 / 类型污染 → 静默作废，不抛异常
    8. 改名：恢复态按最新 custom_title 重算标题（与冷扫一致）
    9. 保存失败（os.replace 抛 OSError）→ 返回 False、不抛、不留临时文件
   10. 未启用快照（state_path=None）→ 不读不写
   11. session_tokens 只留近 14 天，但「今天」的口径不变
"""
import datetime as dt
import json
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent), str(HERE)]

import state_cache                                   # noqa: E402
from scan_service import Tracker                     # noqa: E402
from scanlib import IncrementalReader                # noqa: E402

OK = 0


def check(cond, msg):
    global OK
    assert cond, "FAIL: " + msg
    OK += 1


# ----------------------------------------------------------------------------
# 造数
# ----------------------------------------------------------------------------
def mk_line(sid, ts_ms, *, in_t=100, out_t=20, credit=1.5, quota=None, ai_title=None):
    line = {
        "type": "assistant",
        "sessionId": sid,
        "cwd": "D:\\demo\\proj",
        "timestamp": ts_ms,
        "message": {"usage": {"input_tokens": in_t, "output_tokens": out_t,
                              "total_tokens": in_t + out_t}},
        "providerData": {"model": "hy4", "rawUsage": {"credit": credit}},
    }
    if quota:
        line["providerData"]["rawUsage"]["quota"] = quota
    if ai_title:
        line["aiTitle"] = ai_title
    return json.dumps(line, ensure_ascii=False)


def make_db(path: Path, titles=None) -> None:
    con = sqlite3.connect(str(path))
    con.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, custom_title TEXT, deleted_at INTEGER)")
    con.execute("CREATE TABLE session_usage (session_id TEXT PRIMARY KEY, used INTEGER NOT NULL,"
                " size INTEGER NOT NULL, updated_at INTEGER NOT NULL, credit_json TEXT)")
    con.executemany("INSERT INTO sessions VALUES (?,?,?)",
                    [(sid, t, None) for sid, t in (titles or {}).items()])
    con.executemany("INSERT INTO session_usage VALUES (?,?,?,?,?)",
                    [("s1", 67500, 300000, 0, None), ("s2", 120000, 300000, 0, None)])
    con.commit()
    con.close()


def eq(x, y):
    """summary 对拍：浮点给 1e-9 相对容差（快照恢复后累加顺序不同，尾数可能差一位）。"""
    if isinstance(x, bool) or isinstance(y, bool):
        return x == y
    if isinstance(x, (int, float)) and isinstance(y, (int, float)):
        return abs(float(x) - float(y)) <= 1e-9 * max(1.0, abs(float(x)), abs(float(y)))
    if isinstance(x, dict) and isinstance(y, dict):
        return set(x) == set(y) and all(eq(x[k], y[k]) for k in x)
    if isinstance(x, list) and isinstance(y, list):
        return len(x) == len(y) and all(eq(p, q) for p, q in zip(x, y))
    return x == y


def norm(s: dict) -> dict:
    """去掉 updated（当前时钟字符串，两次扫描必然不同）。"""
    s = dict(s)
    s.pop("updated", None)
    return s


def cold(root, state=None):
    t = Tracker(root, state_path=state)
    t.scan_once()
    return t


def main():
    tmp = Path(tempfile.mkdtemp(prefix="wb_b19_"))
    root = tmp / "projects"
    (root / "demo").mkdir(parents=True)
    state = tmp / "island-state.json"
    db = tmp / "workbuddy.db"
    make_db(db, {"s1": "旧名"})

    now_ms = int(time.time() * 1000)
    ts = now_ms - 2000                       # 早于 tracker 启动 → 不进流速窗口
    reset = int(time.time()) + 3600          # 未过期的配额窗口
    quota = {"model": "hy4", "percent": 42, "reset_at": str(reset)}
    f1 = root / "demo" / "s1.jsonl"
    f2 = root / "demo" / "s2.jsonl"
    f1.write_text(mk_line("s1", ts, quota=quota, ai_title="AI 标题一") + "\n"
                  + mk_line("s1", ts + 10, in_t=200, out_t=40) + "\n", encoding="utf-8")
    f2.write_text(mk_line("s2", ts + 20, credit=0.25) + "\n", encoding="utf-8")

    old_db = os.environ.get("WORKBUDDY_DB_PATH")
    os.environ["WORKBUDDY_DB_PATH"] = str(db)
    try:
        # ---------- 1. 无变化 ----------
        a = cold(root, state)                       # 快照不存在 → 冷扫
        check(state_cache.load(state, root) is None, "没有快照文件时 load 返回 None")
        s_cold = a.summary()
        check(a.save_state() is True, "冷扫后写快照成功")
        check(state.exists() and not state.with_suffix(".json.tmp").exists(),
              "快照已落盘且不留临时文件")
        check(state_cache.load(state, root) is not None, "刚写的快照能通过完整校验")
        b = Tracker(root, state_path=state)
        check(len(b.restored_sids) == 2, "恢复出两个会话（s1 / s2）")
        b.scan_once()
        check(b.restored_sids == set(), "标题补齐只做一轮")
        s_warm = b.summary()
        check(eq(norm(s_warm), norm(s_cold)), "无变化：恢复扫描的 summary 与冷扫逐字段相等")
        check(s_warm["files"] == 2 and s_cold["files"] == 2, "files = 现存文件数（快照不存 files）")
        check(s_warm["today"]["ratePerSec"] == 0.0, "流速不跨进程恢复（重启后归零）")
        check(len(s_warm["quota"]) == 1 and s_warm["quota"][0]["percent"] == 42.0,
              "配额曲线随快照恢复")
        check(s_warm["active"][0]["ctx"] == {"used": 120000, "size": 300000},
              "上下文占用仍每轮从库里读权威值")
        by_name = {x["name"]: x for x in s_warm["active"]}
        check(by_name["旧名"]["ctx"] == {"used": 67500, "size": 300000},
              "s1 的上下文取库里的权威值")

        # ---------- 2. 追加新行 ----------
        with open(f1, "a", encoding="utf-8") as fh:
            fh.write(mk_line("s1", ts + 30, in_t=300, out_t=60, credit=2.5) + "\n")
        check(state_cache.load(state, root) is not None, "追加新行不算可疑，快照仍可用")
        w2 = cold(root, state)
        c2 = cold(root, None)
        check(eq(norm(w2.summary()), norm(c2.summary())), "追加新行：恢复扫描 == 冷扫")
        check(w2.summary()["today"]["token"] == c2.summary()["today"]["token"],
              "今日 token 与冷扫一致（新增行只被算了一次）")
        check(w2.summary()["today"]["token"] > s_cold["today"]["token"],
              "追加的那行确实被算进去了")

        # ---------- 3. 末尾残行 ----------
        half = mk_line("s2", ts + 40, in_t=500, out_t=10)
        f3 = root / "demo" / "s3.jsonl"
        f3.write_text(mk_line("s2", ts + 35) + "\n" + half[:30], encoding="utf-8")
        t3 = cold(root, state)
        check(t3.save_state() is True, "带残行的状态也能写快照")
        with open(f3, "a", encoding="utf-8") as fh:
            fh.write(half[30:] + "\n")
        w3 = cold(root, state)
        c3 = cold(root, None)
        check(eq(norm(w3.summary()), norm(c3.summary())), "残行补齐：恢复扫描 == 冷扫")
        f3.unlink()

        # ---------- 4. 截断 / 重写变短 ----------
        t4 = cold(root, state)
        check(t4.save_state() is True, "重写前先落一份快照")
        f2.write_text(mk_line("s2", ts + 50, in_t=7, out_t=3) + "\n", encoding="utf-8")
        check(state_cache.load(state, root) is None, "文件变短 → 快照整份作废")
        w4 = cold(root, state)
        c4 = cold(root, None)
        check(eq(norm(w4.summary()), norm(c4.summary())), "截断重写：退回冷扫且与冷扫相等")

        # ---------- 5. 原地重写（长度不变） ----------
        t5 = cold(root, state)
        check(t5.save_state() is True, "原地重写前先落一份快照")
        before = f2.stat().st_size
        f2.write_text(mk_line("s2", ts + 50, in_t=7, out_t=3, credit=9.5) + "\n",
                      encoding="utf-8")
        check(f2.stat().st_size == before, "构造出长度不变的原地重写")
        check(state_cache.load(state, root) is None, "原地重写 → 指纹不符，快照作废")
        w5 = cold(root, state)
        c5 = cold(root, None)
        check(eq(norm(w5.summary()), norm(c5.summary())), "原地重写：退回冷扫且与冷扫相等")

        # ---------- 6. 文件被删除 ----------
        t6 = cold(root, state)
        check(t6.save_state() is True, "删除前先落一份快照")
        f1.unlink()
        check(state_cache.load(state, root) is None, "快照里的文件没了 → 整份作废")
        w6 = cold(root, state)
        c6 = cold(root, None)
        check(eq(norm(w6.summary()), norm(c6.summary())), "文件被删：退回冷扫且与冷扫相等")
        check(state_cache.dump(t6) is None, "保存时发现已读文件不在 → 不写快照")
        check(t6.save_state() is False, "save_state 同样拒绝写")
        f1.write_text(mk_line("s1", ts, quota=quota, ai_title="AI 标题一") + "\n",
                      encoding="utf-8")

        # ---------- 7. 损坏 / 版本 / root / 类型污染 ----------
        t7 = cold(root, state)
        check(t7.save_state() is True, "先写一份干净快照用于做污染实验")
        good = json.loads(state.read_text(encoding="utf-8"))

        state.write_text("{ 这不是 JSON", encoding="utf-8")
        check(state_cache.load(state, root) is None, "非法 JSON → 作废")
        Tracker(root, state_path=state)                  # 不许抛
        check(True, "损坏快照不会让 Tracker 构造抛异常")

        def variant(mut):
            d = json.loads(json.dumps(good))
            mut(d)
            state.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
            return state_cache.load(state, root)

        check(variant(lambda d: d.update(v=999)) is None, "schema 版本不符 → 作废")
        check(variant(lambda d: d.update(root="/somewhere/else")) is None, "日志根变了 → 作废")
        check(variant(lambda d: d["totals"][next(iter(d["totals"]))].update(t="很多")) is None,
              "totals 类型被污染 → 作废")
        check(variant(lambda d: d["reader"][next(iter(d["reader"]))].update(offset=-5)) is None,
              "offset 为负 → 作废")
        check(variant(lambda d: d["quota"].update(hy4={"not-a-number": []})) is None,
              "quota 窗口键非数字 → 作废")
        # last 是字符串，结构校验过得去；真正拦住它的是 restore 的转换阶段。
        # 这里要断言的是「不留半恢复状态」，而不是 load 一定返回 None。
        d = json.loads(json.dumps(good))
        d["active"][next(iter(d["active"]))]["last"] = "昨天"
        state.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
        t_bad = Tracker(root, state_path=state)
        check(t_bad.restored_sids == set() and t_bad.totals == {} and t_bad.active == {}
              and t_bad.reader.export_state() == {},
              "active.last 不是 ISO 时间 → 恢复失败且 tracker 保持冷态")
        state.write_text(json.dumps(good, ensure_ascii=False), encoding="utf-8")

        # ---------- 8. 改名 ----------
        con = sqlite3.connect(str(db))
        con.execute("UPDATE sessions SET custom_title='新名' WHERE id='s1'")
        con.commit()
        con.close()
        t8 = cold(root, state)
        check(t8.save_state() is True, "改名前落一份快照")
        con = sqlite3.connect(str(db))
        con.execute("UPDATE sessions SET custom_title='最新名' WHERE id='s1'")
        con.commit()
        con.close()
        w8 = cold(root, state)
        c8 = cold(root, None)
        names = {a_["name"] for a_ in w8.active_list()}
        check("最新名" in names, "恢复态按最新改名重算标题（快照里的旧名不生效）")
        check(eq(norm(w8.summary()), norm(c8.summary())), "改名后恢复扫描 == 冷扫")

        # ---------- 9. 保存失败 ----------
        with mock.patch.object(state_cache.os, "replace", side_effect=OSError("boom")):
            ok = t8.save_state()
        check(ok is False, "os.replace 抛 OSError → save_state 返回 False")
        check(not state.with_suffix(".json.tmp").exists(), "写失败不留临时文件")
        check(state_cache.load(state, root) is not None, "写失败不破坏上一份好快照")

        # ---------- 10. 未启用快照 ----------
        t10 = Tracker(root)
        check(t10.state_path is None and t10.save_state() is False, "未启用快照：不读不写")
        check(t10.restored_sids == set(), "未启用快照：没有恢复态会话")

        # ---------- 11. session_tokens 裁剪 ----------
        old_day = int((dt.datetime.now() - dt.timedelta(days=20)).timestamp() * 1000)
        f4 = root / "demo" / "s4.jsonl"
        f4.write_text(mk_line("s4", old_day, in_t=900, out_t=100) + "\n"
                      + mk_line("s4", ts, in_t=10, out_t=5) + "\n", encoding="utf-8")
        t11 = cold(root, state)
        dumped = state_cache.dump(t11)
        check(dumped is not None, "裁剪场景能写快照")
        old_key = dt.datetime.fromtimestamp(old_day / 1000).strftime("%Y-%m-%d")
        today_key = dt.datetime.now().strftime("%Y-%m-%d")
        check(old_key not in dumped["session_tokens"].get("s4", {}), "20 天前的 session_tokens 被裁掉")
        check(today_key in dumped["session_tokens"].get("s4", {}), "今天的 session_tokens 保留")
        check(t11.save_state() is True, "裁剪后的快照落盘")
        w11 = cold(root, state)
        c11 = cold(root, None)
        check(eq(norm(w11.summary()), norm(c11.summary())), "裁剪后恢复扫描 == 冷扫")
        check(eq(w11.totals, c11.totals), "totals 不裁剪：与冷扫逐项相等")

        # ---------- 12. 写盘凭据 ----------
        t12 = cold(root, state)
        check(t12.save_state() is True, "正常状态可以写快照")
        t12_noscan = Tracker(root, state_path=state)        # 恢复了但本轮还没扫
        check(state_cache.dump(t12_noscan) is None,
              "没有「读取那一刻」stat 凭据的 tracker 不写快照")
        t12b = cold(root, state)
        f2.write_bytes(f2.read_bytes())                     # 长度不变、内容相同，但 mtime 变了
        check(state_cache.dump(t12b) is None,
              "读完到写盘之间被原地动过（长度不变）→ 不写快照")
        check(t12b.save_state() is False, "save_state 同样拒绝写")

        # ---------- 13. 大小写与超大快照 ----------
        rd = IncrementalReader()
        rows1, _ = rd.read(f2)
        check(len(rows1) > 0, "先正常读一遍")
        rows2, _ = rd.read(Path(str(f2).replace(f2.name, f2.name.upper())))
        check(rows2 == [], "同一文件换个大写写法再读：不会当成新文件从头重读")
        check(len(rd.export_state()) == 1, "读取状态里只有一份（键按 normcase 归一）")

        t13 = cold(root, state)
        check(t13.save_state() is True, "改名前落一份快照")
        f2.rename(f2.with_name(f2.name.upper()))       # 扩展名也变大写 → _walk 不再扫它
        check(state_cache.load(state, root) is None,
              "扩展名被改成大写、本轮扫不到 → 快照作废（否则与冷扫口径对不上）")
        w13 = cold(root, state)
        c13 = cold(root, None)
        check(eq(norm(w13.summary()), norm(c13.summary())), "大小写改名后恢复扫描 == 冷扫")

        big = tmp / "big-state.json"
        big.write_text("x" * (state_cache.MAX_STATE_BYTES + 1), encoding="utf-8")
        check(state_cache.load(big, root) is None, "超大快照文件直接判为坏文件")

        print("B19 ALL PASS (%d checks)" % OK)
    finally:
        if old_db is None:
            os.environ.pop("WORKBUDDY_DB_PATH", None)
        else:
            os.environ["WORKBUDDY_DB_PATH"] = old_db


if __name__ == "__main__":
    main()
