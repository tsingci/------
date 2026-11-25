# ChartAudit｜科研论文图表核验工作台

输入论文 PDF 与可选的 XLSX 或 CSV，查看图、正文和源数据的核对结果。点击核验项可以定位 PDF 证据和源表单元格。遇到歧义时可选择由 AI 给出建议，或由作者确认。任务记录会显示实际参与的处理方式。

## Windows 本地启动

在项目根目录运行下面的命令。需要 Python 3.12 和 Node.js。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r backend/requirements.txt waitress
.\start-local.ps1
```

浏览器打开 [本地工作台](http://127.0.0.1:8872)。默认只监听本机。需要改端口时运行 `.\start-local.ps1 -Port 8872`。

## 视觉模型

默认供应商是中国移动云 ecloud，协议为 OpenAI Chat Completions。模型为 deepseek-v4.1-flash。设置本地模型密钥时运行下面的命令并按提示输入。模型密钥以密文保存，主密钥在独立文件中，应用启动时从后端读取。

```powershell
.\.venv\Scripts\python.exe run_local.py --set-ecloud-key
```

要使用其他供应商，可在网页的供应商设置中填写名称、接口地址、模型和密钥。管理令牌由服务端生成，保存在本机的 `.runtime/admin-token`，仅供管理员读取。密钥不随供应商列表返回。生产环境应把主密钥与数据库分开保存，仅对服务账号开放，并通过 HTTPS 访问。首次部署保留实际使用 CodeArts、云资源创建与部署的证据。

## 真实论文演示

项目本地样例使用 Rudgalvyte 等发表于 eLife 的开放论文，DOI 为 10.7554/eLife.103497。PDF 第 6 页有图 2。作者发布的配套 Excel 中，“Figure 2a”工作表 P 列的 106 个数值均值为 80.2895，与 PlotGround 对应题目的 80.29% 一致。核验时使用原始论文和同版本的补充材料。PlotGround 使用的 bioRxiv v2 原稿也已下载到论文目录。预印本原稿的图 2 在第 25 页，配套数据位于数据集目录中的 613419_file05.xlsx。期刊版和预印本的 PDF 页码各自保存。

- [正式论文的出版页面](https://doi.org/10.7554/eLife.103497)
- [开放获取 PDF 原文件](https://pmc-oa-opendata.s3.amazonaws.com/PMC12043318.1/PMC12043318.1.pdf)
- [作者发布的图 2 源数据](https://pmc-oa-opendata.s3.amazonaws.com/PMC12043318.1/elife-103497-fig2-data1.xlsx)
- [PlotGround-1k 数据来源](https://huggingface.co/datasets/yhzhang3/PlotGround-1k)

这两份出版文件在本机分别放在 `论文/Rudgalvyte-et-al-eLife-103497.pdf` 和 `论文/elife-103497-fig2-data1.xlsx`。运行数据、模型密钥及第三方下载文件均由 Git 忽略。
