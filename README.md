# ChartAudit｜科研论文图表核验工作台

输入论文 PDF 与可选的 XLSX 或 CSV，查看图、正文和源数据的核对结果。点击核验项可以定位 PDF 证据和源表单元格。遇到歧义时可选择由 AI 给出建议，或由作者确认。任务记录会显示实际参与的处理方式，可将结果、证据锚点和处理记录一起导出为 JSON。

## Windows 本地启动

在项目根目录运行下面的命令。需要 Python 3.12 和 Node.js。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r backend/requirements.txt waitress
.\start-local.ps1
```

浏览器打开 [本地工作台](http://127.0.0.1:8872)。默认只监听本机。需要改端口时可用 `.\start-local.ps1 -Port 8873`。

## 命令行提取 PDF 图表

`extract_figures.py` 是独立的小工具，用程序从论文 PDF 中定位带图注的整图，并尝试把带 A、B、C 等真实面板标记的复合图切成子图。它不调用 AI，也不接入网页审计流程。程序无法确认图注或子图边界时，会在清单里标成“待复核”，不猜位置。当前版本不提取表格。

需要 Python 3.12。首次使用可在项目根目录安装依赖：

```powershell
python -m pip install -r backend/requirements.txt
```

提取整图及可识别的子图：

```powershell
python extract_figures.py "论文/Rudgalvyte-et-al-eLife-103497.pdf" --output "outputs/pdf-extract-demo"
```

也可以使用短参数 `-o`，并指定 PNG 清晰度倍率：

```powershell
python extract_figures.py "论文/我的论文.pdf" -o "outputs/我的论文图表" --zoom 2
```

输出目录中每个成功定位的整图有一张 PNG；若能可靠识别子图，会另外生成如 `Figure-2_标题-(A).png` 的子图 PNG。`manifest.json` 记录图号、图注、PDF 页码、整图与子图的页面坐标、像素框、文件名及处理状态。输入 PDF 只读，不会被修改；遇到同名输出文件时会自动加编号，避免覆盖。

若已有旧版整图清单（例如 v2）而只想补做子图切分，可使用：

```powershell
python extract_figures.py "论文/我的论文.pdf" -o "outputs/旧提取结果" --enrich-existing
```

补做时会校验输入 PDF 与清单记录的是同一份文件，并保留原有整图记录及 PNG。不要把另一个 PDF 指向该输出目录。

本项目的 eLife 样例已经放在 `extracted/`。运行以下命令可打开独立的位置核对页；左侧选整图或子图，右侧会跳到 PDF 对应页并显示其框线：

```powershell
python extracted/serve_viewer.py
```

浏览器打开 `http://127.0.0.1:8766/extracted/`。该页面只用于检查 JSON 坐标与 PDF 位置，不属于主系统。

## 视觉模型

默认供应商是中国移动云 ecloud，协议为 OpenAI Chat Completions。模型为 deepseek-v4.1-flash。设置本地模型密钥时运行下面的命令并按提示输入。模型密钥以密文保存，主密钥在独立文件中，应用启动时从后端读取。

```powershell
.\.venv\Scripts\python.exe run_local.py --set-ecloud-key
```

要使用其他供应商，可在网页的供应商设置中填写名称、接口地址、模型和密钥。管理令牌由服务端生成，保存在本机的 `.runtime/admin-token`，仅供管理员读取。密钥不随供应商列表返回。生产环境应把主密钥与数据库分开保存，仅对服务账号开放，并通过 HTTPS 访问。首次部署保留实际使用 CodeArts、云资源创建与部署的证据。

## 真实论文演示

首页「核验原论文全篇」载入正式论文和出版方源表。「演示源表差异」使用同一篇论文与测试用 Excel 副本，可查看差异及 PDF 与工作表的高亮。

首页「图 2B 对照演示」提供可重复操作的两个样例。两套都只验收图 2B 的 T60 目标柱。

- **完整通过样例**用原论文和出版方源表。T60 的 `cmk-1(lf)` 组在 Figure 2a!P4:P109 的 106 个观测齐全，页面应显示该项通过。全篇核验入口可以另行检查其他图表和正文。
- **残缺 AI 复核样例**使用标注为演示副本的 PDF 和缺少观测的 Excel。P30:P52 留空，共缺 23 个观测。打开待复核项，点击「让 AI 判断」可查看 AI 找到的线索和补充材料建议。空白仍记为缺失，系统保留待复核。
- 两个样例的 XLSX 可在首页分别下载。残缺样例旁提供配套 PDF。

项目本地样例使用 Rudgalvyte 等发表于 eLife 的开放论文，DOI 为 10.7554/eLife.103497。PDF 第 6 页有图 2。作者发布的配套 Excel 中，“Figure 2a”工作表 P 列的 106 个数值均值为 80.2895，与 PlotGround 对应题目的 80.29% 一致。核验时使用原始论文和同版本的补充材料。PlotGround 使用的 bioRxiv v2 原稿也已下载到论文目录。预印本原稿的图 2 在第 25 页，配套数据位于数据集目录中的 613419_file05.xlsx。期刊版和预印本的 PDF 页码各自保存。

- [正式论文的出版页面](https://doi.org/10.7554/eLife.103497)
- [开放获取 PDF 原文件](https://pmc-oa-opendata.s3.amazonaws.com/PMC12043318.1/PMC12043318.1.pdf)
- [作者发布的图 2 源数据](https://pmc-oa-opendata.s3.amazonaws.com/PMC12043318.1/elife-103497-fig2-data1.xlsx)
- [PlotGround-1k 数据来源](https://huggingface.co/datasets/yhzhang3/PlotGround-1k)

这两份出版文件在本机分别放在 `论文/Rudgalvyte-et-al-eLife-103497.pdf` 和 `论文/elife-103497-fig2-data1.xlsx`。对照演示用的两份 XLSX 和配套 PDF 存放在 `outputs/chartaudit-demo-20261125/`，可用 `CHARTAUDIT_DEMO_DIR` 改用其他目录。运行数据、模型密钥、演示副本和第三方下载文件均由 Git 忽略。

## 运行范围与验收

首页的「纯 AI 判断 · 测试」由所选视觉模型识别图、表和正文的对应关系。可填写 PDF 页码和目标子图。要复测人工基准，上传完整样例的 PDF 与 XLSX，填第 6 页和 `Figure 2B`。留空时，测试模式每次最多覆盖前 6 个识别到的图表页。

任务完成或进入待复核后，点「导出 JSON」保存报告、PDF、源表和当前选中的证据。首页的「导入 JSON」会建一条恢复记录，并打开保存的核验项、PDF 高亮及 Excel 工作表和单元格高亮。JSON 含有原始论文和源表，分享前请按原件权限处理。

- 常规线性柱状图可按刻度和柱高读数。源表与图里的单位、数值、系列和正文结论在能确定对应关系时逐项核对。复合图可为指定子图配置区域和源表映射。
- 文件可选上传源表。材料不足时，报告显示仅 PDF 或待复核，并保留已经找到的证据。无法确定的密集曲线、通用架构图和模糊截图需要人工确认。
- LaTeX 论文先导出 PDF 供核验。基础流程图和架构图按可见文字、箭头及对应正文核对。复杂结构或缺少独立实现依据时保留待复核。
- 当前运行环境为本地。比赛云端联调、RDS／Redis 和 CodeArts 部署记录可在正式部署阶段接入。

后端验收命令为 `python -m pytest backend/tests -q`，需要安装 pytest。前端在 frontend 目录运行 `npm.cmd run build`。真实样例通过和受控差异两个入口可用来检查 PDF 与 XLSX 的定位。

在本地服务运行后，可安装 Playwright 并执行 `python frontend/tests/pdf_preview_smoke.py`。脚本用真实论文在第 4、6 页之间往返切换，并在缩放和改变窗口大小后检查 PDF 正文画布的像素内容。
