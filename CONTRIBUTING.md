# 贡献指南

> 文件说明：说明如何本地运行、修改、验证与提交改动。欢迎 Issue 和 Pull Request。

## 本地运行

报告主程序**零第三方依赖**，Python 3.8+ 直接运行即可（仅打包时才需要 PyInstaller）：

```bash
python wb_usage_app.py --no-open
```

生成 `WBtool_report.html` 后用浏览器打开即可。想自动打开浏览器就去掉 `--no-open`。

灵动岛（`island_qt/`）是唯一需要第三方依赖的部分：

```bash
pip install PySide6-Essentials
python island_qt/main.py --self-test 20    # 20 秒后自检退出，无需人工盯屏
```

## 代码结构

| 位置 | 作用 |
|---|---|
| `scanlib.py` | **共享解析内核**：读 jsonl、判时间戳单位、抽可展示字段的唯一实现，报告与灵动岛共用。`Line` / `Row` 的字段契约由 `island_qt/_probe_b16.py` 钉死，改内部实现前先跑它 |
| `wb_usage_app.py` → 数据扫描层 | `collect_all()` 逐行解析 jsonl，只提取统计字段；`scan_old_files()` 只读找出超期文件 |
| `wb_usage_app.py` → `HTML_TEMPLATE` | 内联 CSS / HTML / JS 的报告模板，占位符 `__DATA__`、`__ALIAS__`；含底部「数据清理」面板 |
| `wb_usage_app.py` → 清理流程 | `clean_execute()`（只读预览 / 备份到 `WBtool_backup/` / 移入回收站）、`send_to_recycle_bin()`（Windows 回收站，零依赖）、`clean_result_html()`（结果页）、`run_clean()`（CLI 入口） |
| `wb_usage_app.py` → 入口逻辑 | 路径解析、浏览器发现、日志、提示页、CLI 参数 |
| `island_qt/` | **灵动岛（PySide6 / Qt 6）**：`window.py` 窗口与形变、`content/` 两态内容、`engine/` 摘屏与弹簧与几何、`ui/theme.py` 主题、`scan_service.py` 扫描线程、`tray.py` 托盘。`_probe_b*.py` 是各批次的量化验收脚本；其中 B10–B18 是回归硬门禁（见下） |
| `island/` | 旧 Electron 工程（已停用），仅用于回退比对 |
| `build.py` | Windows 打包脚本 |

## 修改后请至少跑一遍

> **解释器**：灵动岛与打包必须用**装了 PySide6 的那个 Python**。本机是 `D:/python/python310/python.exe`；
> PATH 上的 `python` 可能是别的运行时（没有 PySide6），用错了探针会报 `ModuleNotFoundError: PySide6`。
> PowerShell 不展开 `island_qt/*.py` 这类通配符，编译检查请逐个文件传入或用 `Get-ChildItem` 展开。

```bash
# 0. 回归硬门禁（改 scanlib / 报表数据层 / 清理流程 / 灵动岛任一处都跑；全部须 PASS / OK）
python island_qt/_probe_b10.py     # 展开态布局算术
python island_qt/_probe_b11.py     # scanlib 口径 + 自定义标题 + 增量读取
python island_qt/_probe_b12.py     # 快照三函数（空扫描不覆盖 / 幂等 / 脱敏）
python island_qt/_probe_b13.py     # 灵动岛 Tracker：配额分窗 / 流速窗口 / 上下文
python island_qt/_probe_b14.py     # 报表配额分桶端到端
python island_qt/_probe_b15.py     # 额度卡轮播 + 离屏绘制 + window 接线
python island_qt/_probe_b16.py     # scanlib 契约快照（Line/Row 字段、两种读取等价）
python island_qt/_probe_b17.py     # 两级删除范围 / 清理预览零副作用 / DATA 隐私键集合
python island_qt/_probe_b18.py     # 几何常量算术 / 定时器停表接线 / 四套主题键 / 画刷一致

# 1. Python 语法
python -c "import py_compile; py_compile.compile('wb_usage_app.py', doraise=True)"

# 2. 生成报告并检查 JS（把最后一个 <script> 内容交给 node --check）
python wb_usage_app.py --no-open

# 3. 前端渲染检查（无头 Edge 导出 DOM，确认没有 undefined / NaN / 空面板）
msedge --headless --disable-gpu --virtual-time-budget=3000 --dump-dom file:///.../WBtool_report.html

# 4. 清理流程（务必只用脱敏合成数据，见下方红线）
python wb_usage_app.py --clean-preview --projects ./demo-logs --days 30 --no-open

# 5. 打包
python build.py
```

改动模板时，请验证「今天 / 近 7 天 / 近 30 天 / 全部」四个范围都能正常重算。
改动清理逻辑时，请分别验证：两级删除范围（近 7 天活跃会话受保护、闲置会话仅清全量超 N 天）、
活跃 / 被触碰文件不命中、预览不移动文件、缺 `--yes` 降级为预览、
备份模式内容完整且可恢复（或回收站模式可还原）。

## 隐私红线（重要）

- **不要**把 `WBtool_report.html`、`WBtool_clean_report.html`、`*.log`、任何含真实项目路径或会话标题的文件提交进仓库，也不要贴进 Issue。
- **不要**让报告内联对话正文、推理文本、工具参数/输出、文件快照内容；清理面板只列相对路径、大小与日期。
- 需要示例数据时，请构造脱敏的合成 jsonl，不要复制本机真实日志。
- **不要**对本机真实日志跑 `--clean --yes` 做验证。清理测试一律放在临时合成目录，
  并确认备份目录在日志目录之外；备份 / 回收站都是可恢复的移动，但仍会移走会话历史。

## 提交规范

- 提交信息用简短中文或英文，说明改了什么、为什么。
- 改动报告界面时，同步更新 `README.md` 的《四、HTML 报告》与 `CHANGELOG.md`。
- 改动清理流程时，同步更新 `README.md` 的《七、数据清理》、命令行参数表与 `CHANGELOG.md`。
- 改动静灵岛交互 / 外观时，同步更新 `README.md` 的《三、灵动岛》，并跑一遍 `python island_qt/main.py --self-test 20`。
- 每个新增文件请在文件头写清它的用途（本项目所有文件都带备注）。
