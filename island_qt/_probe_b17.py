# -*- coding: utf-8 -*-
"""B17 探针：报表数据层契约 + 数据清理「两级删除范围」与默认只读。

不依赖 pytest，直接 `python island_qt/_probe_b17.py`。全部数据走临时目录里的**脱敏合成 jsonl**，
绝不对本机真实日志跑清理（红线 #6）；备份目录 / 日志 / 快照全部改到临时目录（monkeypatch app_dir / HOME），
回收站调用被打成记录器，不碰系统回收站。

覆盖点：
    A. scan_old_files 两级删除范围（近 7 天活跃永不清除 / 闲置仅清全量超 N 天 / 无时间戳退化 mtime / 非 jsonl 忽略）
    B. clean_execute：预览零副作用；备份模式先复制校验再删原件 + manifest；回收站模式走 send_to_recycle_bin；
       路径越界 / 大小不一致 → 中止且不动其它文件
    C. CLI：--clean 缺 --yes 降级为预览；--days<1 拒绝；--clean-preview 与 --clean 互斥
    D. run_clean 预览结果页：不含日志目录绝对路径，只含相对路径
    E. collect_all 输出契约：records / sessions / daily 的键集合固定，记录里只允许 4 个字符串字段，
       任何正文类键都不可能出现（隐私护栏）
    F. HTML_TEMPLATE 占位符恰为 __DATA__ / __ALIAS__；替换后无残留；build_report 端到端
"""
import datetime as dt
import json
import os
import shutil
import sys
import tempfile
import time
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent)]

import wb_usage_app as A  # noqa: E402

OK = 0


def check(cond, msg):
    global OK
    assert cond, "FAIL: " + msg
    OK += 1


def _line(ts, sid="s1", model="m", inp=10, out=5, title="演示会话", proj="C:\\Users\\demo\\proj\\app"):
    return json.dumps({
        "type": "assistant", "timestamp": int(ts * 1000), "sessionId": sid, "cwd": proj, "aiTitle": title,
        "providerData": {"model": model, "usage": {"input_tokens": inp, "output_tokens": out},
                         "rawUsage": {"credit": 0.5}},
    }, ensure_ascii=False)


def _touch(path: Path, days_ago: float):
    t = time.time() - days_ago * 86400
    os.utime(path, (t, t))


def _write(path: Path, lines, mtime_days_ago=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    if mtime_days_ago is not None:
        _touch(path, mtime_days_ago)


def main():
    tmp = Path(tempfile.mkdtemp(prefix="wb_b17_"))
    app_dir = tmp / "app"                     # 备份 / 日志落到这里，不碰仓库目录
    app_dir.mkdir()
    home = tmp / "home"; home.mkdir()         # 快照落到这里，不碰 ~/.wbtool
    orig_app_dir, orig_home = A.app_dir, A.HOME
    A.app_dir = lambda: app_dir
    A.HOME = home
    now = time.time()
    try:
        # ================= A. scan_old_files =================
        root = tmp / "projects"
        _write(root / "a" / "recent.jsonl", [_line(now - 2 * 86400)], mtime_days_ago=40)     # 规则1：近 7 天有对话
        _write(root / "a" / "idle10.jsonl", [_line(now - 10 * 86400)], mtime_days_ago=10)    # 闲置 10 天，未满 30 → 保留
        _write(root / "b" / "sub" / "old40.jsonl", [_line(now - 40 * 86400)] * 3, mtime_days_ago=40)  # 可清除
        _write(root / "b" / "nots.jsonl.txt", [_line(now - 40 * 86400)], mtime_days_ago=40)  # 非 jsonl 忽略
        nots = root / "c" / "notimestamp.jsonl"                                               # 无时间戳 → 退化 mtime(35 天前)
        _write(nots, [json.dumps({"type": "user", "message": {"role": "user"}})], mtime_days_ago=35)
        fresh_mtime = root / "d" / "old-content-new-mtime.jsonl"                             # 内容很旧但今天被触碰 → 规则1 保护
        _write(fresh_mtime, [_line(now - 60 * 86400)], mtime_days_ago=0)
        info = A.scan_old_files(root, 30)
        rels = sorted(f["rel"].replace("\\", "/") for f in info["files"])
        check(rels == ["b/sub/old40.jsonl", "c/notimestamp.jsonl"], "两级范围：只命中闲置且全量超 30 天的两个文件")
        check(info["protectedRecent"] == 2, "近 7 天有对话(2 天前) + 今天被触碰 的两个会话受规则1保护")
        check(info["idleKept"] == 1, "闲置 10 天但未满 30 天 → 保留计数")
        check(info["bytes"] == sum(f["size"] for f in info["files"]), "bytes = 命中文件大小之和")
        f40 = next(f for f in info["files"] if f["rel"].endswith("old40.jsonl"))
        check(f40["lines"] == 3 and f40["last"] == dt.date.fromtimestamp(now - 40 * 86400).isoformat(), "行数与最晚记录日期")
        check("C:" not in json.dumps(info) and "Users" not in json.dumps(info), "清单只含相对路径，不含盘符 / 用户名")
        info5 = A.scan_old_files(root, 5)
        check(any(f["rel"].endswith("idle10.jsonl") for f in info5["files"]), "--days 5 → 10 天前的闲置文件也可清除")
        check(all(not f["rel"].endswith("recent.jsonl") and not f["rel"].endswith("new-mtime.jsonl") for f in info5["files"]),
              "无论阈值多小，近 7 天活跃 / 今日触碰的文件永不清除")
        check(A.scan_old_files(tmp / "nope", 30)["files"] == [], "目录不存在 → 空清单，不抛")

        # ================= B. clean_execute =================
        info, moved, dest, mode = A.clean_execute(root, 30, apply=False, mode="backup")
        check(moved == [] and dest is None and mode == "backup", "预览：不移动、无去向")
        check(all((root / f["rel"]).exists() for f in info["files"]), "预览后原文件全部还在")
        check(not (app_dir / "WBtool_backup").exists(), "预览绝不创建备份目录")

        info, moved, dest, mode = A.clean_execute(root, 30, apply=True, mode="backup")
        check(len(moved) == 2 and mode == "backup", "备份模式：处理了 2 个文件")
        check(dest is not None and app_dir in dest.parents and dest.name.startswith("20"), "备份目录在 app_dir/WBtool_backup/<时间戳>/")
        check(not any((root / f["rel"]).exists() for f in moved), "原文件已移除")
        for m in moved:
            bak = dest / m["rel"]
            check(bak.is_file() and bak.stat().st_size == m["size"], "备份文件存在且大小一致：" + m["rel"])
        manifest = json.loads((dest / "manifest.json").read_text(encoding="utf-8"))
        check(manifest["mode"] == "backup" and sorted(x["rel"] for x in manifest["files"]) == sorted(x["rel"] for x in moved),
              "manifest 记录相对路径与去向")
        check((root / "a" / "recent.jsonl").exists() and (root / "a" / "idle10.jsonl").exists(), "受保护 / 未满阈值文件原封不动")

        # 回收站模式：记录器代替真实调用
        calls = []
        orig_recycle = A.send_to_recycle_bin
        A.send_to_recycle_bin = lambda paths: (calls.append(list(paths)) or (True, []))
        try:
            root2 = tmp / "projects2"
            _write(root2 / "x.jsonl", [_line(now - 50 * 86400)], mtime_days_ago=50)
            _write(root2 / "keep.jsonl", [_line(now - 86400)], mtime_days_ago=1)
            info, moved, dest, mode = A.clean_execute(root2, 30, apply=True, mode="recycle")
            check(len(calls) == 1 and len(calls[0]) == 1 and calls[0][0].endswith("x.jsonl"), "回收站模式只把可清除文件交给 send_to_recycle_bin")
            check(Path(calls[0][0]).is_absolute() and Path(calls[0][0]).resolve() == (root2 / "x.jsonl").resolve(), "传入的是日志目录内的绝对路径")
            check(dest == "回收站" and moved[0]["rel"] == "x.jsonl", "去向文案与 moved 清单")
            check((root2 / "x.jsonl").exists(), "记录器不删文件 → 原文件仍在（说明删文件的动作只发生在 send_to_recycle_bin 里）")
        finally:
            A.send_to_recycle_bin = orig_recycle

        # 越界 / 大小不一致 → 中止，不动其它文件
        root3 = tmp / "projects3"
        _write(root3 / "ok.jsonl", [_line(now - 50 * 86400)], mtime_days_ago=50)
        _write(root3 / "bad_size.jsonl", [_line(now - 50 * 86400)], mtime_days_ago=50)
        real_scan = A.scan_old_files
        fake_info = real_scan(root3, 30)
        for f in fake_info["files"]:
            if f["rel"].endswith("bad_size.jsonl"):
                f["size"] += 1                               # 预览之后文件被改大了
        A.scan_old_files = lambda *a, **k: fake_info
        try:
            try:
                A.clean_execute(root3, 30, apply=True, mode="backup")
                check(False, "大小不一致应中止")
            except RuntimeError as e:
                check("大小与预览不一致" in str(e), "大小与预览不一致 → RuntimeError")
            check((root3 / "ok.jsonl").exists() and (root3 / "bad_size.jsonl").exists(), "中止时所有原文件都还在")
            fake_info2 = real_scan(root3, 30)
            fake_info2["files"] = [dict(fake_info2["files"][0], rel="..\\..\\escape.jsonl")]
            A.scan_old_files = lambda *a, **k: fake_info2
            try:
                A.clean_execute(root3, 30, apply=True, mode="backup")
                check(False, "越界路径应中止")
            except RuntimeError as e:
                check("异常路径" in str(e), "相对路径越出日志目录 → RuntimeError")
        finally:
            A.scan_old_files = real_scan

        # ================= C. CLI =================
        ns = A.parse_args(["--clean"])
        check(ns.clean is True and ns.yes is False and ns.mode == "recycle", "--clean 缺 --yes：yes=False（将降级预览），默认 recycle")
        check(A.parse_args(["--clean-preview"]).clean_preview is True, "--clean-preview")
        check(A.parse_args(["--days", "3"]).days == 3 and A.parse_args([]).days == A.CLEAN_DAYS_DEFAULT, "--days 默认 30")
        try:
            A.parse_args(["--clean", "--clean-preview"])
            check(False, "互斥参数应报错")
        except SystemExit:
            check(True, "--clean 与 --clean-preview 互斥")
        rc = A.main(["--days", "0", "--no-open", "--out", str(tmp / "x.html")])
        check(rc == 2, "--days 0 → 返回 2，拒绝执行")

        # ================= D. run_clean 预览结果页 =================
        root4 = tmp / "projects4"
        _write(root4 / "old.jsonl", [_line(now - 50 * 86400)], mtime_days_ago=50)
        out_html = tmp / "clean_preview.html"
        backup_root = app_dir / "WBtool_backup"
        before = {p.relative_to(backup_root) for p in backup_root.rglob("*")} if backup_root.exists() else set()
        ns = A.parse_args(["--clean", "--days", "30", "--no-open", "--projects", str(root4), "--out", str(out_html)])
        rc = A.run_clean(ns)
        html = out_html.read_text(encoding="utf-8")
        check(rc == 0 and (root4 / "old.jsonl").exists(), "--clean 不带 --yes：文件原封不动")
        check("只读预览" in html and "没有移动任何文件" in html, "结果页写明只读预览")
        check("--yes" in html, "结果页提示需要 --yes 才执行")
        check(str(root4) not in html and str(root4).replace("\\", "/") not in html, "结果页不含日志目录绝对路径")
        check("old.jsonl" in html, "结果页含相对路径清单")
        after = {p.relative_to(backup_root) for p in backup_root.rglob("*")} if backup_root.exists() else set()
        check(after == before, "预览前后备份目录内容完全不变（零副作用）")

        # ================= E. collect_all 输出契约 =================
        root5 = tmp / "projects5"
        rows = [
            _line(now - 3600, "s1", "m1", 10, 5, "标题A"),
            _line(now - 3500, "s1", "m1", 20, 6, "标题A"),
            _line(now - 3400, "s2", "m2", 7, 3, "标题B", proj="C:\\Users\\demo\\other"),
            json.dumps({"type": "function_call", "timestamp": int(now * 1000), "sessionId": "s1",
                        "name": "read_file", "arguments": "{\"path\": \"secret\"}"}),
            json.dumps({"type": "credit-usage", "timestamp": int(now * 1000), "sessionId": "s1",
                        "providerData": {"credit": 2.5, "source": "image"}}),
            json.dumps({"type": "reasoning", "timestamp": int(now * 1000), "message": {"content": "推理正文不得出现"}}),
            "{bad json",
        ]
        _write(root5 / "p" / "s.jsonl", rows)
        data = A.collect_all(root5)
        check(set(data) == {"records", "daily", "sessions", "genCredit", "quota", "totalLines", "oldFiles"}, "顶层键集合固定")
        check(data["totalLines"] == 7, "坏行也计入总行数")
        check(len(data["records"]) == 3, "只有带 usage 的 LLM 调用行进 records")
        # v3.3.3：records 去掉 h（前端从未引用，热力图走 daily.hours）；
        # s 由 36 字节会话 UUID 改为 sessions 下标，报告体积因此小约 1.2 MB。
        rec_keys = {"d", "m", "p", "s", "i", "o", "t", "c", "cm", "ch", "th", "cr", "oc"}
        check(all(set(r) == rec_keys for r in data["records"]), "records 键集合固定（14 个，无 h）")
        check(all(k in {"d", "m", "p"} for r in data["records"] for k, v in r.items() if isinstance(v, str)),
              "records 里的字符串只允许 日期/模型/项目 三个字段（会话已是下标）")
        _nsess = len(data["sessions"])
        check(all(r["s"] is None or (isinstance(r["s"], int) and 0 <= r["s"] < _nsess)
                  for r in data["records"]),
              "records.s 只允许 None 或落在 sessions 范围内的下标")
        check([r["s"] for r in data["records"]] == [0, 0, 1],
              "s1 的两条记录映射到下标 0，s2 映射到 1（不同会话未被并成一个）")
        check(sum(r["t"] for r in data["records"]) == 51 and abs(sum(r["cr"] for r in data["records"]) - 1.5) < 1e-9,
              "token / 积分逐项累加")
        check(data["records"][0]["p"].endswith("app") and data["records"][2]["p"].endswith("other"), "项目取自 cwd（真实工作目录）")
        sess = {s["id"]: s for s in data["sessions"]}
        check(set(sess) == {"s1", "s2"} and all(set(s) == {"id", "title", "cwd", "first", "last", "lines"} for s in sess.values()),
              "sessions 键集合固定")
        check(sess["s1"]["title"] == "标题A" and sess["s1"]["lines"] == 4,
              "会话标题取 aiTitle；lines 计入该会话所有带 sid 的行（含 credit-usage，共 4）")
        check(data["genCredit"] == [{"d": dt.date.today().isoformat(), "a": 2.5, "src": "image"}], "生成工具独立积分")
        day = dt.date.today().isoformat()
        d = data["daily"][day]
        check(set(d) == {"tools", "types", "status", "hours", "images", "reasoning", "snapshots", "genCredit", "genEvents", "lines"},
              "daily 键集合固定")
        check(d["tools"] == {"read_file": 1} and d["reasoning"] == 1 and d["genCredit"] == 2.5 and d["genEvents"] == 1, "daily 行为统计")
        forbidden = {"content", "rawContent", "text", "message", "msg", "prompt", "arguments", "reasoning_text"}
        found = []

        def walk(o):
            if isinstance(o, dict):
                for k, v in o.items():
                    if k in forbidden:
                        found.append(k)
                    walk(v)
            elif isinstance(o, list):
                for v in o:
                    walk(v)
        walk(data)
        check(not found, "数据里不存在任何正文类键：" + str(found))
        blob = json.dumps(data, ensure_ascii=False)
        check("推理正文不得出现" not in blob and "secret" not in blob and "read_file" in blob,
              "正文 / 工具参数不会进数据；工具名可以（排行榜需要）")
        check(data["oldFiles"]["files"] == [], "今天写的文件不会被列为可清除")

        # ================= F. 模板占位符与端到端 =================
        import re
        placeholders = set(re.findall(r"__[A-Z_]+__", A.HTML_TEMPLATE))
        check(placeholders == {"__DATA__", "__ALIAS__"}, "模板占位符恰为 __DATA__ / __ALIAS__")
        html = A.HTML_TEMPLATE.replace("__DATA__", "{}").replace("__ALIAS__", "{}")
        check(not re.search(r"__[A-Z_]+__", html), "替换后无占位符残留")
        out_rep = tmp / "report.html"
        p, calls, lines = A.build_report(root5, out=out_rep, do_open=False)
        rep = p.read_text(encoding="utf-8")
        check(calls == 3 and lines == 7, "build_report 返回调用次数 / 行数")
        check(f'"appVersion": "{A.__version__}"' in rep and '"appName": "WBtool"' in rep, "报告内联版本号与程序名")
        m = re.search(r"const DATA = (.*?);\nconst ALIAS", rep, re.S)
        check(m is not None and len(json.loads(m.group(1))["records"]) == 3, "DATA 可解析且记录数正确")
        check("推理正文不得出现" not in rep and "secret" not in rep, "报告 HTML 不含正文 / 工具参数")
        check((home / ".wbtool" / "snapshots").is_dir(), "快照写到临时 HOME（不碰真实 ~/.wbtool）")
        empty = tmp / "empty"; empty.mkdir()
        p2, c2, l2 = A.build_report(empty, out=tmp / "notice.html", do_open=False)
        n = p2.read_text(encoding="utf-8")
        check(c2 == 0 and l2 == 0 and "数据目录里还没有会话记录" in n, "目录为空 → 友好提示页（不生成空报表）")
        p3, c3, l3 = A.build_report(tmp / "missing_dir", out=tmp / "notice2.html", do_open=False)
        check(c3 == 0 and "未找到 WorkBuddy 数据目录" in p3.read_text(encoding="utf-8"), "目录不存在 → 友好提示页")

        print("B17 ALL PASS (%d checks)" % OK)
    finally:
        A.app_dir, A.HOME = orig_app_dir, orig_home
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
