# 开发与维护

运行环境仍为 Python 3.11+ 标准库和已安装的官方 Codex CLI。Node.js 22.13+、Ruff、ESLint、Prettier 仅供开发检查，不进入运行依赖。

## 模块职责

| 文件 | 职责与扩展位置 |
| --- | --- |
| `quota_policy.py` | 额度校验、候选周期、结果证据和时间常量；纯计算，不访问数据库或网络 |
| `storage.py` | SQLite 事务、状态、去重记录、采样和月度归档；数据格式升级在此兼容处理 |
| `core.py` | 额度连接与调度状态机；保留原有 `Store` 和规则函数导入接口 |
| `schedule_queue.py` | 检测繁忙期间的持久化时间修改队列 |
| `rpc.py` | 官方 CLI 进程、协议和网络边界 |
| `tasks.py` / `task_runtime.py` | 任务持久化调度 / 原生目录选择、执行前校验和进程生命周期 |
| `app.py` / `task_api.py` / `http_support.py` | 服务入口与额度路由 / 任务路由 / 有界 JSON 读取和静态资源清单 |
| `ui.html` / `ui.css` / `ui.js` | 页面结构 / 样式 / 状态渲染和交互；事件在脚本内绑定 |
| `chart-data.js` | 无 DOM 依赖的图表计算；浏览器和 Node 测试使用同一实现 |
| `navigation.js` / `tasks.js` | 页面定位 / 兼容保留的任务界面脚本 |
| `release_manifest.json` | 唯一安装与打包清单；新增运行文件必须加入 `install` |

浏览器脚本按 `chart-data.js`、`ui.js`、`navigation.js`、`tasks.js` 顺序加载。共享入口限于 `QuotaCharts`、`QuotaNavigation.refresh()` 和现有会话 token。HTTP 参数在进入业务逻辑前校验，路由不得直接拼接用户传入的本地文件路径。

## 本地检查

在项目根目录运行：

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements-dev.txt
npm ci

.venv\Scripts\python -m ruff check .
.venv\Scripts\python -m ruff format --check .
npm run lint
npm run format:check

python -X utf8 -m unittest test_connection_baseline test_structure -v
npm test
```

需要自动排版时运行 `.venv\Scripts\python -m ruff format .` 与 `npm run format`。先执行受影响模块的测试；跨模块重构使用 `python -X utf8 -m unittest discover -v`。测试使用临时数据库和模拟 RPC，不应发送真实模型请求。

连接保护文件及方法保留既有源码哈希，由 `test_connection_baseline.py` 校验；相应格式豁免在 `pyproject.toml` 和 `core.py` 中显式标注。时间常量移至 `quota_policy.py`，仍对照原有基线值检查。禁止为使检查通过而改写基线哈希。

## 打包与验证

`python -X utf8 build_release.py` 先校验清单、全部文件和路径，再构建临时 ZIP；普通替换失败会恢复旧包和校验文件。相同输入生成相同 ZIP。`Install.ps1` 使用同一清单，校验通过后才停止既有程序；数据目录不属于安装文件。

新增浏览器资源还须加入 `http_support.STATIC_ASSETS`。`test_structure.py` 检查运行模块依赖及页面资源是否都包含在安装清单中。GitHub Actions 执行同样的静态检查、测试和构建，版本与审核发布流程遵循 `AGENTS.md`。
