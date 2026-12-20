# -*- coding: utf-8 -*-
"""island_qt/state_cache.py — 灵动岛首扫状态快照（把上次的扫描结果当起点）。

为什么需要：Tracker 每次启动都从零全量重扫日志目录（本机 615 MB / 108 文件实测
6.3 s），而绝大多数文件在上次运行后一个字节都没变。快照把「每个文件读到哪、已经
聚合出了什么」落盘，下次启动只读新增字节，首份数据从 6 s 级降到亚秒级。

口径保证（比「缓存」两个字重要得多）：
  * 快照只保存**已经算好的聚合**与**读取偏移**，不保存任何日志正文；
  * 恢复后仍然走原来的 `scan_once()`，解析与聚合公式一行没改；
  * 恢复前逐文件校验（存在性、size、mtime_ns、offset 之前 256 字节的 SHA1），
    任何一项对不上就整份丢弃、退回冷扫 —— 宁可多花几秒，也不猜；
  * 写盘前还要有「读取那一刻」的 stat 凭据（`Tracker.file_stat`），读完被原地动过
    就不写；
  * **不保存** `flow` / `session_flow`：流速的语义就是「只算启动后的用量」，
    重启后必须归零；
  * **不保存** `files`：它每轮由 `_walk` 重新登记，恢复后与冷扫同为「现存文件数」；
  * 任何 IO / 类型 / 版本错误都静默降级为冷扫，绝不把异常抛给扫描线程。

隐私：快照里会有会话 ID、会话标题、项目路径、模型名、token 计数与配额百分比
（都是本机展示所需），**没有对话正文**。它与 island-prefs.json 同目录，删掉即回到
冷扫，不影响正确性。
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
from typing import Any, Dict, Optional

from prefs import data_dir

# 解析口径或本文件结构一变就 +1：旧快照会被 load() 直接判为作废（宁可冷扫）。
SCHEMA_VERSION = 1
# offset 之前这么多字节参与指纹校验。文件被原地重写时这一段几乎必然变化。
TAIL_BYTES = 256
# session_tokens 只留最近这么多天。它只服务「今天这个会话用了多少」，
# 更早的天数对任何展示都没有影响，却会让快照随运行时间无限变大。
SESSION_TOKEN_KEEP_DAYS = 14
# 正常快照在百 KB 级；超过这个量级几乎一定是坏文件 / 被塞了垃圾，直接当没有。
MAX_STATE_BYTES = 16 * 1024 * 1024


def default_state_path() -> Optional[Path]:
    """默认快照位置：%APPDATA%/WBtool-island/island-state.json（与偏好文件同目录）。

    目录建不出来（%APPDATA% 只读等）就返回 None：调用方按「不启用快照」处理，
    灵动岛照常冷扫启动，而不是在启动阶段抛异常。
    """
    try:
        return data_dir() / "island-state.json"
    except OSError:
        return None


# ----------------------------------------------------------------------------
# 读写辅助
# ----------------------------------------------------------------------------
def _stat(path: str) -> Optional[tuple]:
    """(size, mtime_ns)；文件不在了返回 None。"""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st.st_size, st.st_mtime_ns


def _tail_sha1(path: str, offset: int) -> Optional[str]:
    """offset 之前最多 TAIL_BYTES 字节的 SHA1；读不到或读不满返回 None。

    只看 offset 之前的内容，所以「文件末尾又被追加」不会让指纹失效，
    而「offset 之前的内容被重写」一定会失效 —— 这正是要区分的两种情况。
    """
    if offset <= 0:
        return ""
    start = max(0, offset - TAIL_BYTES)
    try:
        with open(path, "rb") as fh:
            fh.seek(start)
            raw = fh.read(offset - start)
    except OSError:
        return None
    if len(raw) != offset - start:
        return None
    return hashlib.sha1(raw).hexdigest()


def _is_num(x: Any) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def _is_int(x: Any) -> bool:
    return isinstance(x, int) and not isinstance(x, bool)


def _is_day(s: Any) -> bool:
    """形如 2026-12-21 的日期键（UNKNOWN_DAY 之类不是）。"""
    return (isinstance(s, str) and len(s) == 10 and s[4] == "-" and s[7] == "-"
            and s[:4].isdigit() and s[5:7].isdigit() and s[8:10].isdigit())


# ----------------------------------------------------------------------------
# 落盘
# ----------------------------------------------------------------------------
def dump(tracker) -> Optional[dict]:
    """把 tracker 的可持久化状态序列化成 dict；拿不准就返回 None，本轮**不写快照**。

    拒绝写盘的三种情况（都因为「写了反而会让下次启动的口径出错」）：
      * 某个已读文件不在了 —— 聚合里还留着它的贡献，快照会让口径偏大；
      * 没有该文件「读取那一刻」的 stat 凭据（`tracker.file_stat`）—— 无法证明
        聚合与磁盘现状对应；
      * 读完到写盘之间文件被原地动过且长度没变 —— stat 分不清追加还是重写。

    已知边界：若在「读完 → 写盘」这几十秒窗口里发生「重写且变长」，stat 与
    offset 之前的指纹都看不出来。WorkBuddy 对 jsonl 只追加不重写，实际不会发生；
    真要较真，可以在恢复后对今天的数据做一次抽样对拍（见 _probe_b19）。
    """
    reader: Dict[str, dict] = {}
    for path, st in tracker.reader.export_state().items():
        rec = tracker.file_stat.get(path)
        if rec is None:
            return None                    # 本轮没扫到它（已删 / 不在 root 下）：没有读取凭据
        r_size, r_mtime = rec
        cur = _stat(path)
        if cur is None:
            return None                    # 文件已不在：聚合里还有它的贡献
        c_size, c_mtime = cur
        offset = int(st["offset"])
        if offset > c_size:               # 保存期间被截断：下次启动必然作废，直接不写
            return None
        if c_size == r_size and c_mtime != r_mtime:
            # 读完到写盘之间被「原地动过」且长度没变：stat 分不清是追加还是重写，
            # 而聚合是按旧内容算的 —— 这一份宁可不要，下次启动冷扫。
            return None
        tail = _tail_sha1(path, offset)
        if tail is None:
            return None
        reader[path] = {
            "offset": offset,
            "buf": base64.b64encode(st["buf"]).decode("ascii"),
            "size": c_size,
            "mtime_ns": c_mtime,
            "tail": tail,
        }

    totals = {
        day: {"t": v["t"], "cr": v["cr"], "in": v["in"], "out": v["out"]}
        for day, v in tracker.totals.items()
    }

    cutoff = (dt.datetime.now() - dt.timedelta(days=SESSION_TOKEN_KEEP_DAYS - 1)).strftime("%Y-%m-%d")
    session_tokens = {}
    for sid, days in tracker.session_tokens.items():
        keep = {d: n for d, n in days.items() if not _is_day(d) or d >= cutoff}
        if keep:
            session_tokens[sid] = keep

    active = {}
    for sid, v in tracker.active.items():
        last = v.get("last")
        if not isinstance(last, dt.datetime) or last.tzinfo is not None:
            return None
        active[sid] = {"last": last.isoformat(), "title": v.get("title", ""),
                       "proj": v.get("proj", "")}

    quota = {
        model: {str(reset): [[float(ms), float(pct)] for ms, pct in pts]
                for reset, pts in windows.items()}
        for model, windows in tracker.quota.items()
    }

    return {
        "v": SCHEMA_VERSION,
        "root": str(tracker.root),
        "savedAt": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "reader": reader,
        "totals": totals,
        "session_tokens": session_tokens,
        "active": active,
        "quota": quota,
    }


def save(path, tracker) -> bool:
    """原子写快照（临时文件 + os.replace）。失败静默返回 False，绝不抛。"""
    data = dump(tracker)
    if data is None:
        return False
    target = Path(path)
    tmp = target.with_suffix(".json.tmp")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")),
                       encoding="utf-8")
        os.replace(tmp, target)
    except (OSError, TypeError, ValueError):
        # TypeError / ValueError：状态里混进了 JSON 表达不了的类型。宁可这次不写，
        # 也不能把异常抛给扫描线程（保存失败只影响下次启动快不快）。
        try:
            tmp.unlink()
        except OSError:
            pass
        return False
    return True


# ----------------------------------------------------------------------------
# 读回
# ----------------------------------------------------------------------------
def _validate(data: dict) -> bool:
    """逐字段类型校验。快照是外部输入，宁可整份作废也不能半恢复。"""
    reader = data.get("reader")
    if not isinstance(reader, dict):
        return False
    for path, st in reader.items():
        if not isinstance(path, str) or not isinstance(st, dict):
            return False
        if not _is_int(st.get("offset")) or st["offset"] < 0:
            return False
        if not isinstance(st.get("buf"), str):
            return False
        if not _is_int(st.get("size")) or not _is_int(st.get("mtime_ns")):
            return False
        if not isinstance(st.get("tail"), str):
            return False

    totals = data.get("totals")
    if not isinstance(totals, dict):
        return False
    for day, v in totals.items():
        if not isinstance(day, str) or not isinstance(v, dict):
            return False
        for k in ("t", "cr", "in", "out"):
            if not _is_num(v.get(k)):
                return False

    session_tokens = data.get("session_tokens")
    if not isinstance(session_tokens, dict):
        return False
    for sid, days in session_tokens.items():
        if not isinstance(sid, str) or not isinstance(days, dict):
            return False
        for d, n in days.items():
            if not isinstance(d, str) or not _is_num(n):
                return False

    active = data.get("active")
    if not isinstance(active, dict):
        return False
    for sid, v in active.items():
        if not isinstance(sid, str) or not isinstance(v, dict):
            return False
        for k in ("last", "title", "proj"):
            if not isinstance(v.get(k), str):
                return False

    quota = data.get("quota")
    if not isinstance(quota, dict):
        return False
    for model, windows in quota.items():
        if not isinstance(model, str) or not isinstance(windows, dict):
            return False
        for reset, pts in windows.items():
            if not isinstance(reset, str) or not isinstance(pts, list):
                return False
            try:
                int(reset)
            except ValueError:
                return False
            for p in pts:
                if not (isinstance(p, list) and len(p) == 2
                        and _is_num(p[0]) and _is_num(p[1])):
                    return False
    return True


def _verify_files(reader: dict) -> bool:
    """逐文件确认「快照里记的偏移仍然可信」。任何一条不成立 → 整份作废。"""
    for path, st in reader.items():
        cur = _stat(path)
        if cur is None:
            return False                    # 文件没了：聚合里还有它的贡献
        size, mtime_ns = cur
        offset = st["offset"]
        if size < offset:
            return False                    # 被截断 / 重写变短
        if size == offset and mtime_ns != st["mtime_ns"]:
            return False                    # 长度没变却动过：原地重写嫌疑
        tail = _tail_sha1(path, offset)
        if tail is None or tail != st["tail"]:
            return False                    # offset 之前的内容变了
    return True


def _walk_jsonl(root) -> set:
    """按 `Tracker._walk` 同一套规则，收集「这一轮真的会被扫到的文件」（normcase 键）。

    恢复前做这次核对，是为了保证「快照里的每个文件本轮都还会被扫到」：
      * 文件被挪到 root 之外、或扩展名被改成大写（`_walk` 只认小写 `.jsonl`）时，
        冷扫不会统计它，而快照里却留着它的贡献 —— 两者就会对不上；
      * 手工伪造的快照可以指向任意存在的文件，同样只有这一步能拦住。
    规则与 `_walk` 保持一致（不跟随符号链接、读不到就跳过），所以它本身就是
    「冷扫会看到什么」的忠实预演。
    """
    out: set = set()
    stack = [str(root)]
    while stack:
        try:
            entries = list(os.scandir(stack.pop()))
        except OSError:
            continue
        for e in entries:
            try:
                if e.is_dir(follow_symlinks=False):
                    stack.append(e.path)
                elif e.name.endswith(".jsonl"):
                    out.add(os.path.normcase(e.path))
            except OSError:
                continue
    return out


def load(path, root) -> Optional[dict]:
    """读快照并做完整校验；任何环节不过关都返回 None（调用方照常冷扫）。"""
    target = Path(path)
    try:
        if target.stat().st_size > MAX_STATE_BYTES:
            return None
        raw = target.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("v") != SCHEMA_VERSION:
        return None
    if data.get("root") != str(root):
        return None
    if not _validate(data):
        return None
    if not _verify_files(data["reader"]):
        return None
    walked = _walk_jsonl(root)
    if not set(data["reader"]).issubset(walked):
        return None                    # 快照里有本轮扫不到的文件 → 口径对不上
    return data


def restore(tracker, data: dict) -> bool:
    """把 load() 通过校验的快照写回 tracker。

    先把所有结构转换好再一次性赋值：中途失败不会留下「恢复了一半」的状态。
    """
    try:
        reader_state = {
            path: {"offset": int(st["offset"]),
                   "buf": base64.b64decode(st["buf"], validate=True)}
            for path, st in data["reader"].items()
        }
        totals = {
            day: {"t": v["t"], "cr": float(v["cr"]), "in": v["in"], "out": v["out"]}
            for day, v in data["totals"].items()
        }
        session_tokens = {sid: dict(days) for sid, days in data["session_tokens"].items()}
        active = {}
        for sid, v in data["active"].items():
            last = dt.datetime.fromisoformat(v["last"])
            if last.tzinfo is not None:
                return False
            active[sid] = {"last": last, "title": v["title"], "proj": v["proj"]}
        quota = {}
        for model, windows in data["quota"].items():
            per = {}
            for reset, pts in windows.items():
                per[int(reset)] = [(float(ms), float(pct)) for ms, pct in pts]
            quota[model] = per
    except (ValueError, TypeError, KeyError):
        return False

    tracker.reader.import_state(reader_state)
    tracker.totals = totals
    tracker.session_tokens = session_tokens
    tracker.active = active
    tracker.quota = quota
    tracker.restored_sids = set(active)
    return True
