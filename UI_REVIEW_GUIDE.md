# r2 页面与操作流程审查指引

本文件用于审查源码。Windows 安装、本机邮箱配置及业务备份恢复见 [README](README.md)。

## 页面与接口

| 功能 | 前端入口 | 后端入口与业务代码 |
| --- | --- | --- |
| 搜索总览 | `/` 的搜索总览，`development/local_dashboard_v3_candidate/static/index.html`、`integration.js` 和 `integration.css` | `preview.py` 的 `GET /api/queue`、`GET /api/contact-review-progress`、`GET /api/merchant-workspace`。地图批次与安全跳过在 `maps_workflow.py`，资料补全进度在 `merchant_pool_review.py`。 |
| 商家管理 | `/` 和 `/workbench` 共用 `queue_ui/queue.js`。列表筛选、跨页勾选和快速选择分别由 `filtered`、选择状态和 `quickPick` 处理。独立入口的结构和样式为 `queue_ui/queue.html`、`queue_ui/queue.css`。 | `GET /api/merchant-workspace`、`GET /api/merchant-record/{id}` 读取统一商家资料。`POST /api/mail-outreach` 接收快速选择请求，`merchant_outreach.py` 用查询范围和稳定商家编号做资格核对与去重。工作区数据来自 `merchant_workspace.py`。 |
| 邮件计划 | `queue_ui/queue.js` 的计划预览、发送前核对、确认、排期及活动面板。 | `POST /api/mail-plan-check` 和 `/api/mail-plans` 用于核对并生成预览，逻辑在 `merchant_mail_plans.py`、`mail_preview.py`。`/api/mail-outreach` 和 `merchant_outreach.py` 负责活动选择、拆批与排程。`/api/mail-schedule` 和 `merchant_mail_schedule.py` 负责确认、后台领取、发送前复核、暂停、取消及回执。 |
| 邮件模板 | `/` 的邮件模板页，`development/local_dashboard_v3_candidate/static/templates.js`。计划内图片预览也使用 `queue_ui/queue.js`。 | `development/local_dashboard_v3_candidate/server.py` 提供 `/api/templates`、`/api/template-save`、`/api/template-publish`、`/api/template-manage`、`/api/template-delete-impact`、`/api/template-delete` 和 `/api/template-asset`。`templates.py` 管理模板与版本，`templates.js` 和 `mail_preview.py` 渲染正文与图片。 |
| 商家回复与跟进 | 商家详情中的「邮件往来」由 `queue_ui/queue.js` 的 `renderCorrespondence` 显示，活动面板读取回复和跟进汇总。 | 商家详情回读已保存往来，`POST /api/merchant-mail-refresh` 同步回执和回复。`merchant_correspondence.py` 与 `merchant_mail_schedule.py` 负责按原信回执关联、去重和归档。 |

## 2026-12-07 正式版回读

- 8794 上的 / 与 /workbench 共用客户开发计划和任务状态。计划列表、单封预览、实际取消结果和草稿删除由 queue_ui/queue.js 接入既有接口。
- 本机保留线索由 static/local-retained.js 呈现城市筛选和列表内详情。模板页的顶部管理和编辑预览切换位于 static/index.html、static/templates.js 与 static/integration.css。
- 正式接口回读的地图版本为 20261207-r2-map-safe-continuation-1，邮件调度版本为 r2-mail-schedule-3。正式回读仅使用读取操作，变更型操作使用隔离数据验收。

## 早期源码审查快照与当时的正式运行

2026-12-07（台北时间）在 8794 只读核对。监听 PID 45556 由当前 r2 目录的 `preview.py --merchant-mode` 启动，数据目录为同一项目内的 `app-data`。

- 正式返回地图版本 `20261202-r2-batch-reconciliation-3`、统一商家工作区版本 `r2-v4-unified-merchants-1` 和邮件调度版本 `r2-mail-schedule-2`。正式服务可读取资料补全进度和邮件活动接口。
- `/` 与 `/workbench` 均可读取，且都引用共享 `queue.js`。两个入口的 HTML 内容与源码一致，页面引用的 13 个 JavaScript 和 CSS 资源逐字节一致。`queue.js` 和 `integration.js` 在进程启动后更新，由正式服务从磁盘提供。Python 服务版本和接口行为有运行证据，进程内每个 Python 模块的源码哈希未独立取得。
- 正式进程能够读取邮件排期，既有内部投递和回复归档曾在正式环境验收。新版发信前错误引导、模板的变更及删除保护、Quincy 安全跳过和活动批量拆分等写操作以隔离证据为准。本次正式核对限于读取页面、静态脚本和接口，未把页面可读取计为业务操作通过。
- 此提交是供后续评审的源码快照。部署、实际投递及状态切换各以正式服务的独立证据为准。
