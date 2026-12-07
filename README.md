# ROKT&RAZO r2

Windows 本机商家开发工作台。支持城市批次采集、商家及历史档案查询、联系方式核验、邮件模板和计划、企业邮箱回执及回复关联。主看板和 `/workbench` 共用本机数据。

## Windows 安装与启动

1. 安装 Python 3.12、Node.js 22 或更新的 LTS 版本（含 npm），以及 Chrome 或 Edge。打开 PowerShell，进入本仓库目录。
2. 运行 `npm.cmd ci`，再运行 `.\01_Install.cmd`。安装脚本建立项目专用 Python 环境，安装时区数据并探测浏览器。
3. 启动 `.\03_Start_Dashboard.cmd -PauseMapQueue`。打开 `http://127.0.0.1:8794/`。保持启动窗口开着。这个参数使地图队列保持暂停，邮件控制由看板单独管理。

新目录可用空数据启动。`02_Import_Collected_Data.cmd` 是早期安装包的配套导入入口，需要原安装包的独立快照。已有业务请按下面的备份恢复顺序操作。

## 本机企业邮箱

将 `inventory_source/.env.example` 复制为同目录的 `.env`，填写发件企业邮箱和唯一的内部测试收件邮箱。在项目终端运行下列命令。设置工具用 Windows 凭据管理器保存授权码，并核验腾讯企业邮箱 SMTP 与 IMAP 登录。授权码输入时无回显。

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\windows\configure_mail.ps1
```

日常核对可在命令末尾加 `-Check`。邮箱配置变更后，下次启动看板时加载。模板、邮件快照、队列及回执随本机 `app-data` 保存。客户发送仍须单独授权。

## 从代码和业务备份恢复

1. 从私有仓库检出已验收的提交或版本标签，在恢复目录安装依赖。
2. 从独立、受访问控制的备份恢复完整 `app-data`。备份应包括商家主库 `seattle-licenses/inventory-live.sqlite3`、`historical-archive.sqlite3`、`merchant-enrichment.sqlite3`、`live-dashboard/`、`maps/` 和其它随业务产生的子目录。运行时备份 SQLite 请使用 SQLite Backup API，并验证 `PRAGMA integrity_check`。也可在计划的停机窗口备份完整数据目录。
3. 在恢复机按上述方法重新配置本机邮箱凭据。先保留邮件发送暂停及内部测试模式，再用 `-PauseMapQueue` 启动。在恢复副本上核对商家、历史档案、既有邮件回执及地图状态，再接替原实例。邮件结果未知的项目先核对发件箱回执。

业务备份独立保管。仓库包含运行代码、依赖锁文件和公开地理参考数据。页面、接口及本次运行核对见 [r2 页面与操作流程审查指引](UI_REVIEW_GUIDE.md)。早期基线的验收记录见 [RELEASE_STATUS.md](RELEASE_STATUS.md)。
