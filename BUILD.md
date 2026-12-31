# 从源码运行和构建

适用版本为 Airborne LiDAR v1.1.0。源码包包含全部应用模块、窗口资源、离线预览模板、自动测试、运行依赖版本以及 Windows 单文件构建脚本。

## Windows x64

1. 安装 64 位 CPython 3.12。
2. 将整个源码包解压到可写目录，保留子目录结构。
3. 双击 `build.cmd` 或在该目录下的 PowerShell 中执行下列命令。

```powershell
py -3.12 -X utf8 build.py
```

脚本在本目录创建 `.venv`，安装 `requirements.txt` 所列依赖，运行自检，用 PyInstaller 生成 `dist\AirborneLiDAR.exe`，最后用生成的 EXE 处理两个模拟架次，确认打包完整。初次安装依赖需要访问软件包索引。构建会更新同名构建产物，请在独立的工作目录执行。`build.cmd` 依次检查已激活的虚拟环境、源码目录下的 `.venv`、`py -3.12` 和 `python`，采用首个可用的 64 位 Python 3.12。若启动器未登记 Python 3.12，可先激活对应环境，再运行 `build.cmd`。

### 直接运行源码

```powershell
py -3.12 build.py --prepare-only
.\.venv\Scripts\python.exe -X utf8 .\src\entry.py
```

### 离线机器构建

在能够下载依赖、使用相同 Windows 架构和 Python 版本的机器上准备 wheel 文件，随后将 `wheelhouse` 目录与源代码一起复制到构建机。

```powershell
py -3.12 -m pip download --only-binary=:all: -r requirements.txt -d wheelhouse
py -3.12 build.py --wheelhouse .\wheelhouse
```

## 检查和测试

不需要航测数据。`tests/simulated_survey.py` 按设备的文件格式生成两个重叠架次，地形、灌丛、设施、轨迹和安装误差都是已知的，因此可以把结果和真值比较。

```powershell
.\.venv\Scripts\python.exe selftest.py            # 几秒，检查依赖、投影、路径和窗口
.\.venv\Scripts\python.exe selftest.py --full     # 约一分钟，另外处理两个模拟架次
.\.venv\Scripts\python.exe -m pip install pytest ruff
.\.venv\Scripts\python.exe -m pytest              # 几分钟，全部自动测试
.\.venv\Scripts\python.exe -m ruff check .
```

自动测试覆盖扫描提示、完整处理、停止和重试、异常退出后的恢复、磁盘空间估算、两架次高程衔接以及窗口操作。模拟数据用来检查程序，仪器的实际精度仍需用真实航测和独立检查点评价。

## 代码结构

一次处理的顺序是 `entry` → `runner` → `pairing` → `production`。窗口和后台任务是两个进程，只通过任务目录中的 JSON 文件交换信息，窗口关闭不影响处理。

| 部分 | 模块 | 作用 |
| --- | --- | --- |
| 入口 | `entry`、`runtime_portable` | 启动窗口或后台任务，确定本地目录 |
| 窗口 | `ui_window`、`ui_prepare`、`ui_jobs`、`ui_storage` | 主窗口、处理数据页、任务记录页、中间结果管理 |
| | `ui_widgets`、`ui_theme`、`ui_text`、`window.qss` | 共用控件、颜色和图标、时间与状态的文字、样式表 |
| | `background`、`results` | 窗口线程之外的耗时操作、识别成果文件夹 |
| 任务 | `jobs`、`runner`、`progress` | 提交、停止、重试和查询任务，单次任务的执行，进度和取消 |
| | `store`、`winapi`、`problems`、`space`、`storage` | JSON 记录、系统调用、出错说明、空间估算、中间结果的清理和搬迁 |
| 扫描 | `pairing`、`survey` | 匹配航带、惯导、定位和检校文件，核对时间和航高 |
| 解算 | `lidar` | 单架次流程：轨迹、航带、平差、写出和核验 |
| | `navigation`、`carrier`、`station` | GNSS/INS 平滑、载波相位、同期基站 |
| | `laser`、`records`、`mosaic`、`adjustment` | 回波定位、LAS 记录读写、格网和拼接、航带高程平差 |
| 拼接 | `combine`、`registration`、`verify_joint` | 同日架次拼接、架次间高程衔接、逐点核验 |
| 日成果 | `production`、`field_build` | 任务编排、日成果流程 |
| | `field_sources`、`local_seams`、`seam_refine` | 选带、航带交界优化 |
| | `field_terrain`、`field_las`、`field_products`、`field_color` | 地面与设施、分类点云、栅格与等高线、同日影像 |
| 交付 | `field_smart`、`field_view`、`field_cloud`、`delivery`、`report` | 智点云分带、查看页、三维预览、复制与校验 |
| 工具 | `parallel`、`reuse` | 线程数与并行、复用已核验的解算结果 |

### 修改时需要注意

- 数值函数只接收 `log` 参数。`log('文字')` 写一行日志，`log.tick(0.4)` 报告进度，`with log.span(a, b)` 把内层进度放进一段区间。每次调用都会检查停止请求，因此较长的循环里应当调用其中之一。
- 改变日成果的算法后，请更新 `field_build.RELEASE`。改变架次间拼接的算法后，请更新 `registration.MODEL`。程序据此判断以前的结果能否直接打开或复用。
- 新的中间结果先写入隐藏文件夹，全部核验后再改名。任务失败或停止时整个删除，下次启动任务时还会清理断电留下的内容。
- 并行线程数默认为逻辑处理器的一半，最多 8 个，可用环境变量 `AIRBORNE_LIDAR_THREADS` 指定。结果与线程数无关。
- 颜色只在 `ui_theme.COLORS` 中定义，样式表用 `$名称` 引用。

源码包不含原始数据、检校文件、个人配置、运行日志或已生成的点云。运行方法与结果说明见 [README.md](README.md)。文件级校验值见 `FILES.sha256`。重新构建时，工具链、路径和文件时间可能影响生成文件的哈希值。
