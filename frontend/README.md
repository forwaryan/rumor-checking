# Frontend

Next.js 单页前端。产品能力/两档/概率维度看主 [README.md](../README.md)；这里只讲前端目录本身的运行方式、目录结构和边界。

更新时间：2026-08-29（Asia/Shanghai）

## 当前实现

- 面向普通用户的单页核查产品，两个视图：**搜索态**（居中输入框 + 示例卡片 + 后端状态点）和**结果态**（判定卡片 + 可折叠的逐条核查/证据/时间线 + 底部执行 trace）
- 直接打开无查询参数的首页时，「开始核查」预选 `deep`，提交前可切换到 `fast`。旧 `?q=` 链接没有 `mode` 时仍使用 `fast`，与兼容 API 请求缺省模式一致。判定路径见主 [README](../README.md#两档核查--秒级-vs-分钟级)。
- 首页创建持久核查任务，通过带 `after` 游标的事件流更新进度。事件按 `stage_key` 聚合成可展开的执行时间线（`lib/trace-steps.ts`）。
- 创建任务后，页面 URL 使用 `?run=<run_id>` 供刷新恢复。仍可用旧的 `?q=&mode=&model=` 链接发起核查。持久任务链接按私有链接管理。

## 在报告里查找留存文本

在「证据来源」或「检索命中」上方输入短语，即可定位第一处。用「上一处」「下一处」或 Shift+Enter / Enter 循环查看，Esc 或「清空」退出查找。蓝色下划线只是查找位置，原来的引文核对、立场和未采信标识不变。按结论筛选只影响逐条核查，不限制查找范围。

- 只查当前报告能打开的留存网页正文和搜索摘要，包括未采信来源。按快照去重，同一 URL 的不同快照分别查找；不搜索改写的卡片说明，也不拼接不同文本。按字面区分大小写，非重叠计数。
- 查找在页面内完成，不补抓，不把查找词写入 URL、日志或本地存储。切换版本或重新核查会清空查找。未命中不说明原网页没有相关内容，尤其是未留存或截断的部分。窗口尺寸变化后会同时调整留存正文内部滚动区和页面，把当前命中保持在固定查找条下方且不被正文容器裁切；收起包含当前命中的来源分区再展开时，会回到原来的位置。
- 定向检查：在 `frontend` 运行 `npm test -- lib/__tests__/evidence-find.test.ts lib/__tests__/evidence-find-dom.test.ts lib/__tests__/evidence-snapshot.test.ts`。其中 DOM 用例用仅测试依赖 `jsdom` 挂载报告页面，检查反复筛选和换版后不会残留旧查找框、原文或标记；不验证浏览器滚动位置。

## 运行

```bash
cd frontend
npm ci               # CI 也用这个（有 package-lock.json）
npm run dev
```

首次开发也可以用 `npm install`，日常和 CI 请用 `npm ci`。

默认地址：`http://127.0.0.1:3000`

WSL/Windows 挂载路径下优先用：

```powershell
powershell -ExecutionPolicy Bypass -File .\frontend\start-local-windows.ps1 -BackendUrl http://127.0.0.1:8000 -Port 3020
```

WSL Node 版本过低时改用：

```powershell
powershell -ExecutionPolicy Bypass -File .\frontend\run-local-windows-checks.ps1 -BackendUrl http://127.0.0.1:8000
```

## 验证命令

```bash
npm run typecheck
npm test
npm run build
```

## 目录

- `app/` — Next.js 页面入口、根布局、全局样式
- `components/` — `analyze-page.tsx`（编排）+ `credibility-header` / `verdict-card` / `claim-list` / `evidence-list` / `possibilities-section` / `search-input` / `timeline-section` / `trace-timeline` / `agent-span-tree` / `run-metrics-panel`
- `lib/` — API client、解析、展示辅助
- `types/` — 前端消费的 `Report` 类型

## 依赖后端接口

- `GET /api/v1/health`、`GET /api/v1/models`、`GET /api/v1/search-sources` 提供页面状态和选项。
- 首页通过 `POST /api/v1/analysis-runs` 创建任务，读取 `GET /api/v1/analysis-runs/{run_id}` 和带 `after` 游标的 `/events`。其余 run 操作和 `POST /api/v1/analyze`、`POST /api/v1/analyze/stream` 的兼容约定见[核查任务接口](../docs/durable-analysis.md#接口)。
- [证据快照验证](../docs/evidence-snapshots.md#验证)涵盖前端引文高亮、来源类型和旧报告兼容。

## 边界

- 共享字段结构以 [../contracts/report.schema.json](../contracts/report.schema.json) 为准
- `next.config.ts` 的 `externalDir` 允许前端读取仓库上层共享文件
- 后端请求失败时页面不伪造本地报告，直接展示错误态与重试入口
- provenance 缺失时保守落到 `unknown`；当前后端只输出 `backend_live` / `backend_mock`
