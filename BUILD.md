# 从源码运行和构建

适用版本为 Airborne LiDAR v1.0.0。完整包包含 36 个应用模块、窗口资源、离线预览模板、运行依赖版本以及 Windows 单文件构建脚本。

## Windows x64

1. 安装 64 位 CPython 3.12，构建机使用 3.12.16。
2. 将整个源码包解压到可写目录，保留子目录结构。
3. 双击 `build.cmd` 或在该目录下的 PowerShell 中执行下列命令。

```powershell
py -3.12 -X utf8 build.py
```

脚本在本目录创建 `.venv`，安装 `requirements.txt` 所列依赖，运行不需要航测数据的自检，再用 PyInstaller 生成 `dist\AirborneLiDAR.exe`。初次安装依赖需要访问软件包索引。构建会更新同名构建产物，请在独立的工作目录执行。没有 Python 启动器时，可用 64 位 Python 3.12 对应的 `python` 命令替代 `py -3.12`。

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

## 目录说明

| 代码 | 作用 |
| --- | --- |
| `src/entry.py`、`src/runtime_portable.py` | 主程序、独立作业入口、本地目录 |
| `src/workbench.py`、`src/ui_skin.py`、`src/project_ui.py` | 窗口、路径选择和任务记录 |
| `src/runner.py`、`src/pairing.py`、`src/survey.py` | 配套查找、时间核对和航高筛选 |
| `src/lidar.py`、`src/navigation.py`、`src/laser.py` | 轨迹解算与回波定位 |
| `src/adjustment.py`、`src/local_seams.py`、`src/seam_choice.py` | 航带平差与接缝选择 |
| `src/production.py`、`src/field_*.py`、`src/delivery_ui.py` | 批处理、地形、分类、LAS 与离线查看页 |
| `selftest.py` | 依赖、坐标系、路径和窗口自检 |
| `THIRD-PARTY-NOTICES.txt` | 随程序分发的第三方组件声明 |

源码包不含原始数据、检校文件、个人配置、运行日志或已生成的点云。运行方法与结果说明见 [README.md](README.md)。自检仅检查运行环境和基本流程。真实解算仍需准备匹配的原始记录与本机载荷参数。文件级校验值见 `FILES.sha256`。重新构建时，工具链、路径和文件时间可能影响生成文件的哈希值。
