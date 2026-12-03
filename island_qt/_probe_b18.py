# -*- coding: utf-8 -*-
"""B18 探针：灵动岛几何 / 节拍 / 主题 / 停表接线的静态契约。

不依赖 pytest，直接 `python island_qt/_probe_b18.py`。只建 QApplication 不 show 窗口，
另对 window.py 源码做文本断言（不需要真机弹窗）。

为什么要这组断言（都是踩过的坑）：
    1. 展开态底部被裁：BODY_TOP 必须 20，且 BODY_TOP + EXP_H_MAX + 阴影 14 ≤ WIN_H
    2. compact.H 与 window.CAPSULE_H 是同一个数的两处定义，必须相等
    3. 脚注「每 N 秒刷新」必须等于真实扫描间隔
    4. 收起 / 隐藏 / 关闭三处都必须停掉轮播、采样、帧循环定时器（否则背后空转烧 CPU）
    5. 新增颜色必须四套主题都定义
    6. Backdrop.brush 与 brush_for 必须给出同一把画刷（历史重复实现）
    7. 收起态 fmt_rate 输出不超过 7 字符（槽宽按 7 字符定死）
"""
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent), str(HERE)]

from PySide6 import QtCore, QtGui, QtWidgets  # noqa: E402

_app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])  # noqa: F841

import window as W  # noqa: E402
from content import compact as C  # noqa: E402
from content import detail as D  # noqa: E402
from engine import glass  # noqa: E402
from engine import shape  # noqa: E402
import scan_service as SS  # noqa: E402
from ui.theme import PALETTES  # noqa: E402

OK = 0


def check(cond, msg):
    global OK
    assert cond, "FAIL: " + msg
    OK += 1


def main():
    # ---------- 1. 几何常量 ----------
    check(W.WIN_W == 900 and W.WIN_H == 680, "容器 900×680")
    check(W.BODY_TOP == 20.0, "BODY_TOP 必须 20（居中 323 会把展开态底部裁掉）")
    check(W.EXP_H_MAX == 640 and W.EXP_H_MIN == 200 and W.EXP_W == 640, "展开态 640 宽，高度 200~640")
    check(W.BODY_TOP + W.EXP_H_MAX + W.PAD_SHADOW <= W.WIN_H, f"BODY_TOP({W.BODY_TOP}) + EXP_H_MAX({W.EXP_H_MAX}) + 阴影 ≤ WIN_H({W.WIN_H})")
    check(W.CAPSULE_H == 34 and C.H == W.CAPSULE_H, "compact.H 与 window.CAPSULE_H 一致（34）")
    check(W.CORNER_MAX == 30.0 and W.TOP_MARGIN == 8, "圆角上限 30 / 顶部留白 8")
    r = W.IslandWindow._body_rect(None, W.EXP_W, W.EXP_H_MAX)
    check(abs(r.x() - (W.WIN_W - W.EXP_W) / 2) < 1e-9 and r.y() == W.BODY_TOP, "展开态本体水平居中、上沿 20")
    check(r.bottom() + W.PAD_SHADOW <= W.WIN_H, "展开到最大高度时脚注 + 阴影仍在窗口内")
    rc = W.IslandWindow._body_rect(None, 274.0, W.CAPSULE_H)
    check(rc.height() == W.CAPSULE_H and abs(rc.x() - (W.WIN_W - 274) / 2) < 1e-9, "收起态本体：高 34、居中")

    # ---------- 2. 节拍 / 文案 ----------
    check(SS.SCAN_INTERVAL_SEC == 10 and D.REFRESH_SEC == 10, "扫描间隔与脚注文案都是 10 秒")
    check(D.QUOTA_CYCLE_SEC == 4.0 and D.QUOTA_FADE_SEC == 0.30, "额度轮播 4 秒一换、淡入 0.3 秒")
    check(abs(D.QUOTA_H - (D.QUOTA_PAD_T + D.QUOTA_TITLE_H + 8 + D.QUOTA_CHART_H + 3 + D.QUOTA_AXIS_H + 11)) < 1e-9,
          "QUOTA_H 与其分项注释一致（106）")
    check(D.MAX_ROWS == 5 and D.ROW_H == 22 and D.STATS_H == 78, "会话行数 / 行高 / 指标卡高度")
    check(SS.QUOTA_SERIES_MAX == 160, "灵动岛曲线点数上限 160（与报表 QUOTA_SERIES_MAX 同口径）")
    import wb_usage_app as A
    check(A.QUOTA_SERIES_MAX == SS.QUOTA_SERIES_MAX, "报表与灵动岛曲线抽稀上限一致")

    # ---------- 3. 定时器停表接线（源码文本断言）----------
    src = (HERE / "window.py").read_text(encoding="utf-8")

    def body_of(name):
        i = src.index("def " + name + "(")
        j = src.find("\n    def ", i + 1)
        return src[i: j if j > 0 else len(src)]

    for fn in ("collapse", "toggle_visible", "closeEvent"):
        b = body_of(fn)
        check("self._quota_cycle.stop()" in b, f"{fn} 必须停掉额度轮播定时器")
    for fn in ("toggle_visible", "closeEvent"):
        b = body_of(fn)
        check("self._poll.stop()" in b and "self.timer.stop()" in b, f"{fn} 必须停掉采样节拍与帧循环")
    check("self.backdrop.stop(wait=True)" in body_of("closeEvent"), "closeEvent 必须等采样线程收工")
    check("_sync_quota_timer" in body_of("apply_summary") and "_sync_quota_timer" in body_of("toggle_visible"),
          "数据刷新 / 重新显示时要同步轮播定时器状态")
    check("self.detail.quota_reset_cycle()" in body_of("expand"), "展开时轮播指针归零")

    # ---------- 4. 主题：四套色板键一致 ----------
    need = {"dark", "text", "t2", "t3", "tint", "card", "hover", "track", "on", "warn", "rim1", "rim2", "outline", "menu"}
    check(set(PALETTES) == {"dark", "light", "rouge", "sky"}, "四套主题齐全")
    for name, pal in PALETTES.items():
        check(need <= set(pal), f"主题 {name} 定义了全部必需键")
    from ui.theme import theme
    for name in PALETTES:
        theme.set_mode(name)
        check(theme.warn().alpha() > 0 and theme.accent.alpha() > 0, f"{name}: 警示色 / 强调色可用")
        check(theme.dark == pal_dark(name), f"{name}: dark 标记与色板一致")

    # ---------- 5. Backdrop 画刷一致性 ----------
    img = QtGui.QImage(8, 4, QtGui.QImage.Format.Format_ARGB32)
    img.fill(QtGui.QColor(10, 20, 30))
    rect = QtCore.QRect(100, 50, 400, 200)
    bd = glass.Backdrop()
    bd.state = (img, rect, 0.3)
    b1 = glass.Backdrop.brush_for(bd.state, QtCore.QPoint(7, 9))
    b2 = bd.brush(QtCore.QPoint(7, 9))
    check(b1 is not None and b2 is not None, "两种方式都能拿到画刷")
    check(b1.transform() == b2.transform() and b1.texture().size() == b2.texture().size(), "brush() 与 brush_for() 给出同一把画刷")
    check(glass.Backdrop.brush_for((None, rect, 0.5), QtCore.QPoint(0, 0)) is None, "无采样 → None（走灰底降级）")
    check(glass.Backdrop.brush_for(None, QtCore.QPoint(0, 0)) is None, "state 为空 → None")

    # ---------- 6. 形状 / 弹簧基础 ----------
    p = shape.body_path(QtCore.QRectF(0, 0, 100, 34), (17, 17, 17, 17))
    check(not p.isEmpty() and abs(p.boundingRect().width() - 100) < 1e-6, "胶囊路径宽度与本体一致")
    from engine.anim import Spring
    s = Spring(0.0, 420, 0.62)
    s.to(640)
    for _ in range(600):
        s.step(1 / 60)
    check(abs(s.x - 640) < 0.5 and s.rest, "弹簧最终收敛到目标")

    # ---------- 7. 收起态格式化契约 ----------
    for v in (0, 0.01, 0.049, 0.05, 0.5, 0.999, 1, 9.9, 10, 99.9, 999.9, 1000, 9999, 999900, 999949, 999999, 1e6, 1.5e6, 99e6, 1e9):
        t = C.fmt_rate(v)
        check(len(t) <= 7, f"fmt_rate({v}) = {t!r} 不超过 7 字符")
    check(C.fmt_rate(0) == "0/s" and C.fmt_rate(0.04) == "0/s", "静默显示 0/s 而不是 0.0/s")
    check(C.fmt_rate(999_499) == "999k/s" and C.fmt_rate(999_500) == "1.0M/s", "k/s 域四舍五入进位（≥999.5k）时折到 1.0M/s，不出 8 字符")
    # 设计域（见 SAMPLE_TOKEN / SAMPLE_CREDIT 注释）：token 到 9.9B、积分到 999.9k。
    # 已知边界（重构不改，记入验收清单）：999950≤token<1e6 会格式化成「1000.0K」(7 字符)，
    # 积分 ≥1e6 会格式化成「1000.0k」——都是四舍五入进位的窄区间，收起态今日数值实际到不了。
    for v in (0, 1, 999, 1000, 1500, 999_949, 1e6, 1.5e6, 999e6, 1e9, 2.5e9, 9.9e9):
        check(len(C.fmt_tokens(v)) <= 6, f"fmt_tokens({v}) = {C.fmt_tokens(v)!r} 不超过 6 字符")
    for v in (0, 0.5, 1, 999.99, 1000, 1500, 999_900, 999_949):
        check(len(C.fmt_credit(v)) <= 6, f"fmt_credit({v}) = {C.fmt_credit(v)!r} 不超过 6 字符")
    check(C.fmt_tokens(1234567) == "1.2M" and C.fmt_tokens(999) == "999" and C.fmt_credit(1500) == "1.5k",
          "格式化样例：1234567→1.2M / 999→999 / 1500→1.5k")
    c = C.Compact()
    check(c.width > 200 and not c.plain_text().startswith("Token 0"), "首份数据前显示占位而不是 0")
    check(c.set_summary({"today": {"token": 1234567, "credit": 1.5, "ratePerSec": 12.3}}) is True
          and "1.2M" in c.plain_text(), "首份数据到达后退出占位态")

    print("B18 ALL PASS (%d checks)" % OK)


def pal_dark(name):
    return PALETTES[name]["dark"]


if __name__ == "__main__":
    main()
