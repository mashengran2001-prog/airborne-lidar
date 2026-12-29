# 机载激光点云处理

**Windows x64 · D-LiDAR2000 · v1.0.0**

[下载 AirborneLiDAR.exe（约 120 MiB）](https://github.com/mashengran2001-prog/airborne-lidar/releases/latest/download/AirborneLiDAR.exe)　·　[下载源码包](https://github.com/mashengran2001-prog/airborne-lidar/releases/download/v1.0.0/AirborneLiDAR-v1.0.0-source.zip)　·　[版本与校验文件](https://github.com/mashengran2001-prog/airborne-lidar/releases/latest)

从原始雷达航带、惯导和机载定位记录生成点云，在本机完成航带平差、接缝优化、分类与智点云分带导出。可直接下载 EXE。需要源码时请选择发布附件 **AirborneLiDAR-v1.0.0-source.zip**，解压后见 `BUILD.md`。GitHub 自动生成的 v1.0.0 源码快照仅包含该标签创建时的说明和截图。

![程序初始界面，示例成果路径](docs/interface.png)

## 准备数据

适用于飞马 D-LiDAR2000 的 80 米航测数据。支持 Livox Avia 的 LVX 1.1 三回波记录。处理使用 CGCS2000 三度带中央经线 114°E（EPSG 4547），高程为椭球高，单位为米。使用前请确认测区、设备型号和检校参数匹配。

| 界面字段 | 选择的内容 |
| --- | --- |
| 原始数据 | 包含 `.lvx` 航带及 `.imr` 惯导记录的文件夹，保留设备原始文件名 |
| 定位数据 | 与原始数据放在一起时可留空。分开存放时选择 POS 目录或一份定位文件，需配套的同名 `.fmnav` 和 `.fmcompb` |
| 设备检校 | 所用载荷的 `.xml` 或含相应设备参数的 `.fmp` 文件，需自行提供 |
| 成果目录 | 选在原始数据和定位目录之外。建议使用空间充足的本地磁盘 |

程序根据原始记录所在目录及其上级目录的航高标记识别 80 米任务，例如 `80m` 或 `80米`。只有实际航高已经确认、标记一致的 80 米架次才适用。若扫描为空，先在「配套详情」检查航高、缺件、时间覆盖和检校信息。

## 运行

1. 双击 `AirborneLiDAR.exe`。首次启动会解压运行库，需等待片刻。
2. 选好上述路径，点击「扫描架次」。查看匹配结果和航迹，勾选要处理的架次。
3. 选择「完整处理」或「仅解算原值」。需要从原始回波重算时，取消「优先复用已核验的成果」。
4. 点击「开始处理」。提交成功后可关闭窗口，重开程序后在「任务记录」查看进度和日志。计算期间请保持电脑运行和磁盘连接。
5. 任务完成后，点击「查看点云」或「成果目录」。可用「打开已有成果」重新查看之前的结果。

程序在本机离线计算，不需要另装 Python、IE 或调用在线基站服务。需要有效的机载定位和惯导数据。无可用同期本地基站观测时，保留机载固定解基准。程序不会补造缺失的观测或检校参数。

## 查看成果

| 内容 | 文件或目录 |
| --- | --- |
| 含航带重叠回波的原值 | 日期目录下的 `raw/<架次号>/mosaic.las` |
| 平差后点云 | `adjusted/<架次号>/mosaic.las` |
| 接缝优化与分类后的主点云 | `products/classified.las`，LAS 1.4 |
| 智点云分带导入 | 同一日期下 `SmartPointCloud` 内的全部 LAS 1.2 格式 3 文件 |
| 地面高程、表面高程、离地高度 | `products/dem.tif`、`dsm.tif`、`height.tif` |
| 离线预览 | 成果根目录中的 `index.html` 和 `cloud.html` |

「仅解算原值」保留重叠回波，只生成原值成果和查看页。「完整处理」还会按航带覆盖和接缝选择实测点，因此分类主点云与原值的点数可能不同。网页预览使用抽样点，完整点数以 LAS 为准。导入智点云时不要再叠加分类主文件、分类子集或预览样本。

## 本地文件

- 独立版的任务记录和计算缓存位于 `%LOCALAPPDATA%\AirborneLiDAR\workspace`。系统盘和成果盘都要预留空间，计算缓存可能比 EXE 大很多。
- 如需同日 RGB 赋色，可将有正确地理配准的三通道正射影像按采集日期命名为 `YYYYMMDD.tif`，放入上述工作目录的 `imagery` 子目录。没有匹配影像时仍可解算、平差和分类，颜色会与加载过同日影像的成果有差异。
- 发行包不附带航测数据、检校文件、遥感影像或预先生成的点云。应用未做代码签名。下载后可用 PowerShell 执行 `Get-FileHash .\AirborneLiDAR.exe -Algorithm SHA256`，与发布页的 `SHA256SUMS.txt` 核对。

第三方组件声明见 [THIRD-PARTY-NOTICES.txt](https://github.com/mashengran2001-prog/airborne-lidar/releases/download/v1.0.0/THIRD-PARTY-NOTICES.txt)。
