# ChartAudit 前端（Vue 3 + Vite + PDF.js）

面向评委演示的论文图表一致性核验工作台：把**论文 PDF**、**作者源表**和**正文结论**放在一起逐项核对，
并给出可点击回原文、原表的证据位置。

## 运行

```bash
npm.cmd ci
npm.cmd run build     # 产物在 frontend/dist
npm.cmd run dev       # 本地开发，默认 http://localhost:5173
```

- 生产构建：纯静态产物，输出到 `frontend/dist`，接口走同源 `/api`。
  `prebuild` 会执行 `sync-pdf-assets.mjs`，把 PDF.js 的 cMap / 标准字体 / wasm 同步到 `public/pdfjs`。
- 开发联调：Vite 把 `/api` 代理到 `http://127.0.0.1:8872`（可用环境变量 `VITE_API_PROXY` 覆盖）。
- 单页路由使用 hash（`#/audit/<id>`），直接刷新深链接可用。

## 页面结构

| 区域 | 内容 |
| --- | --- |
| 首页 | 上传 PDF（可附 CSV / XLSX）→ `POST /api/audits`；「使用内置样例」→ `POST /api/demo`；本次会话的任务列表 |
| 结果列表 | 关键字搜索 + 状态筛选（全部 / 差异 / 待复核 / 通过 / 仅 PDF），点击选中一项 |
| 差异摘要 | 顶部直接写出结论（不同状态下分别叫差异摘要 / 核验摘要 / 待复核原因），可展开详细字段与「已核对」清单 |
| 同项证据 | 一条结果的多处 PDF 区域与源表区域可切换，切换后左右两侧同步跳转 |
| 左栏 PDF | PDF.js 渲染，自动跳到证据页；归一化区域高亮；正文行号标注（`L12`）与行位置指示 |
| 右栏源表 | `/source` 返回的工作表；自动切换到证据所在工作表，滚动并高亮 `A1 range`（表头/行号同步标色） |
| 右栏流程 | 真实 `events` 渲染：actor（程序 / OCR / AI / 人工）+ 状态 + 一句话结果，可展开详情、点击跳到关联结果 |
| 待复核 | 下拉选择候选 + 「人工确认」（`action:'human'`）或「让 AI 判断」（`action:'ai'`）；已处理的项显示记录 |
| 供应商设置 | 自定义名称 / base_url / 模型 / 密钥 + 管理员令牌；密钥与令牌只在内存，绝不出现在界面或 localStorage |

## 接口约定

```
GET    /api/health                                  -> { ok }
GET    /api/providers                               -> { providers:[{id,name,base_url,model,has_key}], default_id }
POST   /api/providers      X-Admin-Token            { name, base_url, model, api_key } -> { provider }
DELETE /api/providers/<id> X-Admin-Token
POST   /api/audits         multipart: pdf, source?, provider_id?, mode=manual|auto -> { id, status }
GET    /api/audits/<id>                             -> { id, status, error, pdf_name, source_name, findings, events }
GET    /api/audits/<id>/pdf                         原始 PDF
GET    /api/audits/<id>/source                      -> { sheets:[{ name, rows }] }
POST   /api/audits/<id>/resolve                     { finding_id, action:'ai'|'human', choice? }
POST   /api/demo                                    -> { id, status }（可选挂载）
```

- `status`：`queued | running | awaiting_review | completed | failed`，前端每 1.2 s 轮询直到终态。
- `finding`：`{ id,title,kind,status,summary,details?,checks?,pdf:[{page,rect,label,line?}],source:[{sheet,range,label}],options? }`。
  `rect` 为归一化 `[x0,y0,x1,y1]`（0..1，原点左上）；`line` 为该页正文行号。
- `details` 允许是字符串或任意对象/数组，前端会转成「字段 + 值」的可读条目（长数组折叠为「前几项 … 末项（共 N 项）」）。
- `event`：`{ id, actor, state, title, detail?, finding_id? }`。只有后端回传过的事件才会出现，不做任何假造。
- 错误统一 `{ error }`；HTTP 401/404/5xx 会转成中文提示。

## 设计约定

- 视觉：白底卡片 + 学术蓝主色，状态色为 通过 / 差异 / 待复核 / 仅 PDF 四色。
- 布局：桌面三栏（结果 / 证据 / 流程），≤1300 px 收起流程栏（可点「流程」展开），≤1120 px 改为单列滚动。
- 缺源表时右栏显示「未提供源表」并列出期望的 `sheet!range`，不伪造成已核对。