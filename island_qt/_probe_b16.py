# -*- coding: utf-8 -*-
"""B16 探针：scanlib 共享内核的契约快照（重构护栏）。

不依赖 pytest、不依赖 Qt，直接 `python island_qt/_probe_b16.py`。全部数据走临时目录。

为什么要这组断言：`Line` / `Row` 是报表与灵动岛唯一的共同语言，任何字段名、顺序、
类型的变化都会同时打坏两端。本探针把契约钉死，重构 scanlib 内部时才有底气：
    1. Line / Row 的字段名与顺序逐字不变
    2. 关键常量（时间戳阈值 / 流速窗口 / 进行中窗口）不变
    3. iter_jsonl 与 IncrementalReader 对同一文件产出完全相同的 Row 序列
       （含坏行、非 dict 行、无时间戳行、半行缓冲、截断重写）
    4. to_line 的回落链：providerData / sessionId / cwd / title / quota 缺失时的取值
    5. norm_usage / num / short_proj / downsample_pts 的边界
    6. custom_titles / session_context 对临时 SQLite 的读取与容错
"""
import datetime as dt
import json
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent)]

import scanlib as S  # noqa: E402

OK = 0


def check(cond, msg):
    global OK
    assert cond, "FAIL: " + msg
    OK += 1


def _row_json(**kw):
    return json.dumps(kw, ensure_ascii=False)


def _mk_db(path: Path) -> None:
    con = sqlite3.connect(str(path))
    con.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, custom_title TEXT, deleted_at TEXT)")
    con.execute("CREATE TABLE session_usage (session_id TEXT, used INTEGER, size INTEGER)")
    con.executemany("INSERT INTO sessions VALUES (?,?,?)", [
        ("s1", "用户改过的名字", None), ("s2", "", None), ("s3", "已删除", "2026-01-01"),
        ("s4", None, None), ("s5", "另一个名字", None)])
    con.executemany("INSERT INTO session_usage VALUES (?,?,?)", [
        ("s1", 67500, 300000), ("s2", 10, 0), ("s3", -5, 1000), ("s5", 400000, 300000)])
    con.commit()
    con.close()


def main():
    tmp = Path(tempfile.mkdtemp(prefix="wb_b16_"))
    try:
        # ---------- 1. 契约：字段名与顺序 ----------
        check(S.Line._fields == ("typ", "sid", "cwd", "proj", "pd", "title", "msg", "nu",
                                 "credit", "original", "thinking", "miss", "hit", "model", "quota"),
              "Line 字段名与顺序逐字不变（15 个）")
        check(S.Row._fields == ("data", "moment", "day"), "Row 字段：data / moment / day")
        check(S.MS_THRESHOLD == 1e11, "MS_THRESHOLD = 1e11")
        check(S.RATE_WINDOW_MS == 15_000, "RATE_WINDOW_MS = 15000")
        check(S.ACTIVE_WINDOW_MIN == 5, "ACTIVE_WINDOW_MIN = 5")
        check(S.UNKNOWN_DAY == "unknown", "UNKNOWN_DAY")

        # ---------- 2. 时间戳 ----------
        sec = 1_700_000_000
        check(S.to_moment(sec) == S.to_moment(sec * 1000), "秒与毫秒解析到同一时刻")
        check(S.to_moment(sec) == dt.datetime.fromtimestamp(sec), "按本地时区")
        check(S.to_moment(True) is None and S.to_moment(False) is None, "bool 不当数字")
        check(S.to_moment(None) is None and S.to_moment("x") is None and S.to_moment(0) is None,
              "None / 字符串 / 0 → None")
        check(S.to_moment(None, mtime_ms=123456789000) == dt.datetime.fromtimestamp(123456789),
              "无时间戳时回落 mtime（毫秒）")
        check(S.to_moment(1e30) is None, "溢出值不抛异常")
        check(S.day_of(None) == "unknown" and S.day_of(dt.datetime(2026, 1, 2)) == "2026-01-02", "day_of")
        check(S.clock_of(None) == "--:--", "clock_of(None) 占位")

        # ---------- 3. 两种读取方式等价 ----------
        p = tmp / "a.jsonl"
        ts_ms = int(time.time() * 1000) - 3600_000
        rows_txt = [
            _row_json(type="assistant", timestamp=ts_ms, sessionId="s1",
                      cwd="C:\\Users\\bob\\proj\\app", aiTitle="T1",
                      providerData={"model": "m1", "usage": {"input_tokens": 10, "output_tokens": 5},
                                    "rawUsage": {"credit": 1.5, "quota": {"model": "m1", "percent": 10,
                                                                          "reset_at": str(int(time.time()) + 3600)}}}),
            "",
            "{not json",
            "[1, 2, 3]",
            _row_json(type="user", timestamp=ts_ms // 1000 + 1),
            _row_json(type="x", foo="bar"),
        ]
        full = "\n".join(rows_txt) + "\n"
        p.write_text(full, encoding="utf-8")

        def shape(rows):
            return [(r.data, r.moment, r.day) for r in rows]

        a = shape(S.iter_jsonl(p))
        rd = S.IncrementalReader()
        b, trunc = rd.read(p)
        check(trunc is False, "首次全量读不算截断")
        check(shape(b) == a, "iter_jsonl 与 IncrementalReader 一次读完产出完全相同的 Row 序列")
        check(len(a) == 5, "空行不产出；坏行与非 dict 行各产出一个 data=None 的 Row")
        check(a[1][0] is None and a[2][0] is None, "坏 JSON / 非 dict → data=None")
        check(a[3][1] is not None and a[3][1] == S.to_moment(ts_ms // 1000 + 1), "秒级时间戳行解析正确")
        check(a[4][1] is None and a[4][2] == "unknown", "无时间戳且无 mtime → moment None / day unknown")
        with_mtime = shape(S.iter_jsonl(p, mtime_ms=ts_ms))
        check(with_mtime[4][1] == S.to_moment(ts_ms), "报表传 mtime 时无时间戳行归到文件时间")

        # 分两次写入：半行留在缓冲里，拼接后与一次读完一致
        p2 = tmp / "b.jsonl"
        head, tail = full[:len(full) // 2], full[len(full) // 2:]
        p2.write_text(head, encoding="utf-8")           # 可能切在 JSON 中间
        rd2 = S.IncrementalReader()
        first, _ = rd2.read(p2)
        check(len(first) <= len(a) and shape(first) == a[:len(first)],
              "半行读取产出的行是完整序列的前缀（半行不会被提前解析）")
        p2.write_text(full, encoding="utf-8")
        second, _ = rd2.read(p2)
        check(shape(first + second) == a, "分两次追加读取 == 一次读完（半行缓冲正确）")
        third, _ = rd2.read(p2)
        check(third == [], "文件没长 → 不产出任何行")
        p2.write_text(rows_txt[0] + "\n", encoding="utf-8")     # 变短 = 被重写
        re_rows, re_trunc = rd2.read(p2)
        check(re_trunc is True and len(re_rows) == 1, "文件变短 → truncated=True 并按全量重读")
        check(shape(re_rows) == shape(S.iter_jsonl(p2)), "重读结果与 iter_jsonl 一致")

        # ---------- 4. to_line 回落链 ----------
        base = {"type": "assistant", "sessionId": "s1", "cwd": "C:\\x\\y", "aiTitle": "AI 标题",
                "providerData": {"model": "m1", "usage": {"inputTokens": 7, "outputTokens": 3, "totalTokens": 10},
                                 "rawUsage": {"credit": 2, "original_credit": 4,
                                              "completion_tokens_details": {"reasoning_tokens": 6},
                                              "prompt_cache_miss_tokens": 5}}}
        mom = dt.datetime(2026, 1, 1, 12, 0, 0)
        ln = S.to_line(S.Row(base, mom, "2026-01-01"), "fb", {"s1": "用户改名"})
        check(ln.title == "用户改名", "custom_title 优先于 aiTitle")
        check(ln.proj == "C:\\x\\y" and ln.pd is base["providerData"], "proj=cwd；pd 原样引用")
        check(ln.nu == {"input": 7, "output": 3, "total": 10, "cache": 0}, "camelCase usage 归一")
        check(ln.credit == 2.0 and ln.original == 4.0 and ln.thinking == 6 and ln.miss == 5 and ln.hit == 0,
              "积分 / 原价 / 思考 / 未命中 / 命中")
        check(ln.model == "m1" and ln.quota is None and ln.typ == "assistant" and ln.sid == "s1", "基本字段")
        ln2 = S.to_line(S.Row(base, mom, "2026-01-01"), "fb", {})
        check(ln2.title == "AI 标题", "无 custom_title 回落 aiTitle")
        ln3 = S.to_line(S.Row({"type": "user", "sessionId": 5, "cwd": None, "message": "x"},
                              None, "unknown"), "fallback")
        check(ln3.sid == "" and ln3.cwd == "" and ln3.proj == "fallback" and ln3.msg == {}, "缺字段回落空值")
        check(ln3.pd == {} and ln3.nu is None and ln3.model == "unknown" and ln3.typ == "user", "无 providerData")
        check(ln3.credit == 0.0 and ln3.original == 0.0 and ln3.thinking == 0 and ln3.miss == 0 and ln3.hit == 0,
              "无 rawUsage 全为 0")
        check(S.to_line(S.Row({"type": 7}, None, "unknown")).typ == "unknown", "type 非字符串 → unknown")
        q = {"model": "hy4", "percent": "42", "reset_at": 123}
        lnq = S.to_line(S.Row({"providerData": {"rawUsage": {"quota": q}}}, mom, "d"))
        check(lnq.quota == {"model": "hy4", "percent": 0, "resetAt": ""}, "quota.percent 非数字→0；reset_at 非字符串→空串")
        lnq2 = S.to_line(S.Row({"providerData": {"rawUsage": {"quota": {"model": "hy4", "percent": 42, "reset_at": "9"}}}},
                               mom, "d"))
        check(lnq2.quota == {"model": "hy4", "percent": 42, "resetAt": "9"}, "quota 正常解析")
        lnq3 = S.to_line(S.Row({"providerData": {"rawUsage": {"quota": {"percent": 42}}}}, mom, "d"))
        check(lnq3.quota is None, "quota 缺 model → None（不补造）")
        check(S.to_line(S.Row(None, None, "unknown")).nu is None, "data=None 也不抛（返回空字段）")

        # ---------- 5. 小工具 ----------
        check(S.num(True) == 0 and S.num("3") == 0 and S.num(3.5) == 3.5 and S.num(None) == 0, "num 排除 bool/非数值")
        c = {}
        S.bump(c, "a"); S.bump(c, "a", 4); S.bump(c, None, 9)
        check(c == {"a": 5}, "bump 累加且忽略 None 键")
        u = S.norm_usage({"input_tokens": 1, "output_tokens": 2, "inputTokensDetails": [{"cached_tokens": 3}, {"cached_tokens": 4}]})
        check(u == {"input": 1, "output": 2, "total": 3, "cache": 7}, "total 缺失用 input+output；cache 从 details 累加")
        check(S.norm_usage({"input_tokens": 5, "output_tokens": 1, "total_tokens": 99, "cache_read_input_tokens": 8})["total"] == 99,
              "有 total 以 total 为准")
        check(S.norm_usage("x") is None and S.norm_usage(None) is None, "非 dict → None")
        check(S.count_image_blocks({"content": [{"type": "image"}, {"type": "text"}], "message": {"content": [{"type": "input_image"}]}}) == 2,
              "只数浅层 content / message.content 里的图片块")
        check(S.short_proj("C:\\Users\\alice\\a\\b\\c\\d") == "b/c/d", "去盘符、剥 Users/<name>、留末 3 段")
        check(S.short_proj("/home/bob/x/y") == "x/y" and S.short_proj("~/x/y") == "x/y", "home / ~ 前缀同样剥掉")
        check(S.short_proj("D:/p/q") == "p/q" and S.short_proj(S.short_proj("C:\\Users\\k\\p\\q")) == S.short_proj("C:\\Users\\k\\p\\q"),
              "幂等：脱敏后再脱敏不变")
        check(S.short_proj("") == "" and S.short_proj(None) == "" and S.short_proj(5) == "", "空 / 非字符串 → 空串")
        pts = [(i, i) for i in range(10)]
        ds = S.downsample_pts(pts, 160)
        check(ds == pts and ds is not pts, "点数不足时原样返回（副本）")
        ds2 = S.downsample_pts(pts, 3)
        check(len(ds2) == 3 and ds2[0] == pts[0] and ds2[1] == pts[4] and ds2[-1] == pts[-1],
              "抽稀到 3 点：首末点必留，中间等距（10 点 → 下标 0/4/9）")
        check(S.downsample_pts([], 5) == [], "空序列 → 空")

        # ---------- 6. SQLite 只读源 ----------
        db = tmp / "wb.db"
        _mk_db(db)
        t = S.custom_titles(db)
        check(t == {"s1": "用户改过的名字", "s5": "另一个名字"}, "custom_title：过滤空串 / NULL / 软删")
        ctx = S.session_context(db)
        check(ctx == {"s1": (67500, 300000), "s3": (0, 1000), "s5": (400000, 300000)}, "session_usage：size<=0 丢弃、负 used 夹到 0")
        check(S.custom_titles(tmp / "missing.db") == {} and S.session_context(tmp / "missing.db") == {},
              "库缺失 → 空表，不抛")
        bad = tmp / "bad.db"
        bad.write_bytes(b"not a sqlite file at all")
        check(S.custom_titles(bad) == {} and S.session_context(bad) == {}, "坏文件 → 空表，不抛")
        before = db.stat().st_mtime_ns
        S.custom_titles(db); S.session_context(db)
        check(db.stat().st_mtime_ns == before, "只读：不改库文件 mtime")

        # ---------- 7. 默认路径的环境变量 ----------
        env_p, env_d = os.environ.get("WORKBUDDY_PROJECTS_DIR"), os.environ.get("WORKBUDDY_DB_PATH")
        try:
            os.environ["WORKBUDDY_PROJECTS_DIR"] = str(tmp / "pp")
            os.environ["WORKBUDDY_DB_PATH"] = str(tmp / "dd.db")
            check(S.default_projects_dir() == tmp / "pp" and S.default_db_path() == tmp / "dd.db", "环境变量覆盖默认路径")
            del os.environ["WORKBUDDY_PROJECTS_DIR"]; del os.environ["WORKBUDDY_DB_PATH"]
            check(S.default_projects_dir() == Path.home() / ".workbuddy" / "projects"
                  and S.default_db_path() == Path.home() / ".workbuddy" / "workbuddy.db", "默认 ~/.workbuddy/...")
        finally:
            for k, v in (("WORKBUDDY_PROJECTS_DIR", env_p), ("WORKBUDDY_DB_PATH", env_d)):
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

        print("B16 ALL PASS (%d checks)" % OK)
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
