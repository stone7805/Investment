# 数据观察｜两融、估值、巴菲特指标与ETF风险指标

面向 GitHub Pages 的静态数据门户。首页依次进入 **两融观察**、**板块估值**、**相对估值**、**巴菲特指标**，风险指标模块已接入四只沪深300ETF占指数流通市值比例，另保留行业景气和研究工具待开发。公开页面只展示已校验的数据；不是实时行情终端，也不构成投资建议。

## 本次升级要点

| 模块 | 页面 | 来源与日期 | 可见内容 |
| --- | --- | --- | --- |
| 两融观察 | `docs/margin.html` | 东方财富两路接口；每项指标标注自身最后有效日 | 融资余额、买入强度、沪深300、历史百分位与趋势 |
| 板块估值 | `docs/valuation.html` | AKShare 中证指数日频接口 `index_hist_csindex` | 预设代码检索、滚动 PE 趋势/分布/样本排名 |
| 相对估值 | `docs/relative_valuation.html` | 韭圈儿 index-data（日频 PE/PB）+ 东方财富中国10年国债收益率 | 八指数五项近五年分位同表：自身 PE、PB，相对沪深300的 PE、PB，以及 ERP |
| 巴菲特指标 | `docs/buffett.html` | AKShare/乐咕乐股 `stock_buffett_index_lg`；一次返回全历史 | A 股总市值/上年度名义 GDP、十年滚动百分位、三张交互图 |
| 风险指标 | `docs/risk.html` | 交易所ETF份额×单位净值；用户提供的沪深300年度市值CSV的 `float_mv`（人民币元） | 五年占比双轴图、固定样本P10/P50/P90参考线与最新历史位置 |
| 门户 | `docs/index.html` | 指向五个独立页面 | 五个模块入口及两个明确标为“待开发”的位置 |

源程序 `buffett/buffett_indicator_china_original.py` 为用户上传稿，保留作口径参照；门户更新采用 `buffett/fetch.py` 与 `buffett/build.py`，不运行原脚本的 PNG 绘图逻辑。

### 巴菲特指标口径

- 比率 = A 股总市值（亿元）÷ 接口返回的**上年度名义 GDP**（亿元）× 100。年度 GDP 是阶段性分母，不是当季 GDP；跨年换值可能出现跳变。
- 每个日期的十年百分位均以该日向前十个日历年（含首尾）的有效比率为样本，同值使用平均秩；有效样本少于 30 日时显示空白。接口目前只给出“日期、收盘价、总市值、GDP”，**没有原脚本描述的近十年百分位列**，故改为本地明确计算。
- 接口中同一日期完全重复的记录只计一次，冲突日期、非正 GDP/市值、未来日期或非有限数会报错；源站连续超过 14 天未给出新日期也会暂停此次部署。本地实测 8 条完全相同的重复日期。数据日期和百分位样本数在页面中直接显示；不把页面构建日当数据日。
- 股票市场与经济总量口径受源站修订影响，百分位只是历史位置，不代表统一的高低估阈值。

## 风险指标：五年ETF占流通市值比例

- 数据快照：`risk_indicator/ratio_snapshot.csv`，2022-01-04—2026-12-16共1200个同日有效交易日；复制自经过验证的 `沪深300etf净资产占比/五年真实口径_2022-2026/五年完整图/data.csv`，完整保留每只ETF金额、沪深300收盘点位和流通市值分母。它是**截至2026-12-16的固定快照**，不是自动每天更新的来源。原始市值文件是用户提供的指数汇总值，不能独立复核每只历史成分股与上游汇总口径。
- 计算：四只ETF的同日资产净值之和÷沪深300同日**流通市值**（年度CSV的 `float_mv`，单位人民币元）×100；绝不使用总市值或自由流通市值。全体有效日按比例从小到大排序，P10/P50/P90使用 `(N−1)×q` 的线性插值分位值，图中三条**固定水平参考线**；最新历史位置使用 `≤最新值` 的有效日占比。双轴右侧沪深300指数点位不能与左侧比例直接作高低比较。
- **每周半自动更新**：你在同花顺下载沪深300指数市值CSV（至少包含上次网站截止日及此后全部交易日），表头须为 `date,total_mv,float_mv,free_float_mv`，三列单位均为人民币**元**；脚本只用 `float_mv` 作分母。若同花顺实际导出为Excel或不同列名、单位，需先另存为上述CSV并明确换算、核验，切勿直接把表头改名假装单位为元。`risk_indicator/weekly_update.py` 全量检查原文件字段、日期、正数与三种市值大小关系；拿 `risk_indicator/market_cap_history.csv` 同日逐列对比已有历史：总市值、流通市值、自由流通市值的相对差异均≤0.1%时保留旧三列；任一列>0.1%则停下，需人工核实后用 `--confirm-revision-date YYYY-MM-DD` 显式放行该日期，届时三列同源修订、重算该日比例。随后自动采集同日四只ETF清算份额、单位净值和沪深300点位，日期逐日完全对齐才生成本地新快照、P10/P50/P90及风险页；今天的原始记录仍会验证，但不发布盘中日期。缺日、错日、重复或来源口径差异一律停下，不用自由流通市值和总市值代替。**脚本不会自行下载同花顺分母，也不会未经审阅自动提交/推送 GitHub**。你也可以每周直接把导出的文件发给我，我核对并更新。
- 执行前先在本仓库根目录打开终端，先试运行：`python risk_indicator/weekly_update.py "你下载的市值文件.csv" --check-only`。预演通过后运行 `python risk_indicator/weekly_update.py "你下载的市值文件.csv"`，只更新本机 `risk_indicator/ratio_snapshot.csv`、`risk_indicator/market_cap_history.csv` 和 `docs/risk.html`；日志在 `risk_indicator/run.log`。先核对网站截至日期、分位值、文件差异，再按你的GitHub正常流程提交并推送**仅这三份风险文件**，等 Actions 的 `preview_push` 成功后再打开线上 `risk.html` 验证。默认不自动上传；若你的本机仓库已有Git提交署名和GitHub登录态，可在预演通过后首次运行时加 `--upload`，自动提交/推送仅三份风险数据及网页文件；脚本不会替你设置Git署名，也不会修改无关文件。上传只证明GitHub收到代码，不代表Actions成功或网页已更新；打开线上页核验才能确认。若不熟悉Git配置，就每周把原始CSV发给我，由我核验后协助发布。年度CSV是你从同花顺导出的汇总值，公开展示/再发布条件仍以其许可为准。
- 页面显示最新有效日、样本量、P10/P50/P90数值和历史位置；交互图用 ECharts，若CDN不可用仍保留页首数值。三条分位线仅描述历史分布，不构成买卖信号。用户尚无同花顺自动接口；不要绕开权限或声明网站已实现无须下载的全自动日更。

## 相对估值：数据、口径与当前限制

- 目标与接口代码：中证2000 `932000.CSI`、创业板指 `399006.SZ`、科创50 `000688.SH`、中证500 `000905.SH`、中证1000 `000852.SH`、深证成指 `399001.SZ`、中证红利 **`000922.CSI`**、证券公司 `399975.SZ`；基准是沪深300 `000300.SH`。特别注意，附件脚本将中证红利映射为 `000922.SH`，实测此代码返回的估值全部为空且价格停在 2024-06-18；`000922.CSI` 返回有效估值，因此新模块按可核验接口代码修正。
- 相对 PE = 目标 PE(TTM) / 同日沪深300 PE(TTM)，相对 PB = 目标 PB / 同日沪深300 PB。**自身 PE/PB 历史分位**则直接以各目标指数自身五年窗口的有效原始交易日为样本，不要求基准同日有效；自身与相对分位均沿用附件 `percentile_of_last` 的 `<= 最新值` 占比口径，但分母不同、分别列出最新有效日与样本量。五年日历窗口从构建截止日向前五年（含首尾），原始 PE/PB 缺失、负数或零值不参与相应统计；相对比值还要求基准同日有效。图中 20%/50%/80% 参考线仅针对相对比值按插值分位数计算。
- 五项分位为：目标指数自身 PE、PB，相对沪深300的 PE、PB，以及 ERP（股权风险溢价）。ERP（百分点）= 100 / 指数 PE(TTM) − 中国10年期国债收益率（%），使用东方财富 `RPTA_WEB_TREASURYYIELD` 的 `EMM00166466` 字段。PE 与国债收益率必须为同一交易日有效值，缺日不前填/后填；原接口休市日可返回空收益率，程序验证后记录空值数量并排除；分位与其他指标同用五年窗口内“<= 最新值”的有效样本占比。ERP 的分位越高只表示历史位置越高，不是买卖建议。五项分位在同一张八指数总览表分别标注当前值、最新有效日与样本数。
- 本地 2026-11-29 快照基于九只指数逐一低频获取的五年序列，以及用户提供且全量校验的 `cn_10y.csv` 升级生成；自动化工作流会顺序拉取东方财富国债数据。八个目标指数各自计算 PE/PB 当前值和自身分位，并保留原有相对沪深300的比值与分位。中证2000 五年窗口内有 **415 条** PE/PB 空缺/非正，仅 **797 个**有效自身 PE/PB 样本，不能称为五年完整有效数据。全部指标的最新有效交易日为 **2026-11-27**（周末不产生新交易数据）；各指标日期和样本量见生成页。每次构建要求每个指标至少 60 条有效样本，最后有效日不得晚于截止日或滞后超过 14 天，否则停止发布。
- `docs/relative_valuation.html` 为提交后的静态预览，页面自带数值、图表与样本日期，图表库 ECharts 需联网。浏览器切换指数不直接连接数据站。`data/` 被 git 忽略，源样本位于本地 `data/relative_seed/`，部署工作流默认自行串行拉取，不依赖这些本地文件。

## 升级已在用的 GitHub 仓库

这是公开仓库 `stone7805/Investment` 的本地工作副本。GitHub Pages 使用 Actions 发布生成的 `docs/`；每次修改须通过相关数据抓取、构建、测试和 `deploy-pages`，再以线上模块实际展示为准。不要上传用户附件原 ZIP（内含二进制依赖和旧样本）；保留 `.github/workflows/update.yml`、`relative_valuation/`、`tests/`、`docs/` 的路径，勿覆盖无关文件。

本次保留“06 / 风险指标”入口与其余模块功能。`.github/workflows/update.yml` 作为唯一部署工作流：推送本地已校验的风险快照和网页时，`preview_push` 构建并部署；定时/手动 Actions 仍更新其余模块，但风险指标仅重新验证版本库中**最后一次手动导入**的快照，不会伪造新交易日。线上以成功部署后实际显示的截至日期为准。

操作步骤：

1. 仓库 `Settings → Pages → Source` 保持 **GitHub Actions**。
2. 在工作副本中审阅 `git diff` 和新增文件，按权限提交、推送到该仓库；若使用网页上传，仅上传本地工作副本中需要修改的源文件与 `docs/` 预览，保持 `.github` 等目录结构。
3. 每周先从同花顺下载覆盖上次截止日及所有新增日的CSV；在本机运行上述 `--check-only` 预演和正式生成命令，审阅本地两个变更文件后单独提交推送；`preview_push` 应重新验证风险快照并部署，随后打开 Pages 的 `risk.html` 比对最新日期、P10/P50/P90。其他模块的定时/手动更新不会在未收到同花顺CSV时擅自改变风险指标日期。
4. 若单个源站接口不通或限流，本次不会部署不完整门户，线上保留上次成功页面。运行记录中的 **Artifacts** 保存 Excel、两类估值 JSON、巴菲特 JSON/CSV 和 `run.log`（90 天）。

## 低频顺序请求与限制

工作流默认在**北京时间工作日 09:15**触发一次（UTC `15 1 * * 1-5`）；GitHub 调度不保证准点。为了降低请求密度：两融接口分页串行、页间至少 3 秒；模块之间各等待 20 秒；估值清单按顺序抓取，每只指数间隔 8 秒；巴菲特指标**只发一次全历史请求**；相对估值的九只指数（含沪深300）及国债收益率分页串行请求、相邻请求至少 12 秒并增加小幅随机等待，已提供且不超过四天的可信 CSV 可在本地显式 `--seed-dir` 时优先复用（Actions 默认不带此参数）。临时网络错误有限次数退避；当能明确识别 401/403/429 限流错误时停止本次更新，不通过伪装身份、换代理或高频重试绕过。**这些措施只能减小负载，不能保证不会被源站限制。** 相对估值的每次更新默认全量下载九条五年序列；如源站有使用条款或配额要求，应以其要求为准。

估值页仅查询 `valuation/indexes.json` 中已成功抓取的中证指数代码。目前示例含 930901（动漫游戏）、931140（医药50）、931454（港股通消费）。输入新代码不会直接联网；要新增支持的指数，先扩清单、核对数据源是否返回“滚动市盈率”，再运行工作流。AKShare 升级可能变更函数名或字段，本项目已经兼容当前 `index_hist_csindex`；接口更改时会明确失败而非虚构数值。

## 本地运行

在项目根目录安装依赖后按**顺序**运行：

```bash
python -m pip install -r requirements.txt
python eastmoney_margin_5y_mergechatgpt.py --years 5 --output data/融资融券近五年合并分析.xlsx
python valuation/fetch.py --config valuation/indexes.json --output data/valuation.json
python buffett/fetch.py --years 10 --output data/buffett.json --csv data/buffett_indicator_data.csv
python relative_valuation/fetch.py --config relative_valuation/indexes.json --output data/relative_valuation.json --min-interval 12  # 含国债收益率串行分页抓取；仅本地验证可传 --yield-seed data/cn_10y.csv
python build_site.py --input data/融资融券近五年合并分析.xlsx --output docs/margin.html
python valuation/build.py --input data/valuation.json --output docs/valuation.html
python buffett/build.py --input data/buffett.json --output docs/buffett.html
python relative_valuation/build.py --input data/relative_valuation.json --output docs/relative_valuation.html
# 每周更新风险页：先检查，再生成本机文件；没有同花顺新文件时跳过这两行
python risk_indicator/weekly_update.py "你下载的市值文件.csv" --check-only
# 仅对你已核实、差异超过0.1%的历史日期增加 --confirm-revision-date
python risk_indicator/weekly_update.py "你下载的市值文件.csv" --confirm-revision-date 2026-12-16
# 可选：若不执行上一行的正式生成，可改为一次完成生成并推送：
# python risk_indicator/weekly_update.py "你下载的市值文件.csv" --upload
python build_portal.py --input portal_template.html --output docs/index.html
python -m unittest discover -s tests -v
```

本地这些命令不会自动执行工作流的模块间隔；定时/手动 Actions 中的顺序间隔由 `.github/workflows/update.yml` 实施。`run.log` 与 `data/` 不应提交仓库；`docs/` 中的预览包含本地实测数据，首次成功运行后由 Pages 构建产物替换。

## 项目结构

- `portal_template.html`, `build_portal.py`：首页及链接完整性校验。
- `site_template.html`, `build_site.py`, `eastmoney_margin_5y_mergechatgpt.py`：两融数据与图表，包含先前的缺失百分位修复。
- `valuation/indexes.json`, `valuation/fetch.py`, `valuation/template.html`, `valuation/build.py`：白名单指数估值。
- `buffett/buffett_indicator_china_original.py`, `buffett/fetch.py`, `buffett/template.html`, `buffett/build.py`：原稿备份、低频抓取、百分位计算和看板。
- `relative_valuation/indexes.json`, `core.py`, `fetch.py`, `upgrade_cache.py`, `template.html`, `build.py`：八指数五项分位、国债收益率顺序抓取/本地旧缓存升级及静态页。
- `risk_indicator/ratio_snapshot.csv`, `market_cap_history.csv`, `fetch_etf.py`, `weekly_update.py`, `build.py`, `template.html`, `docs/risk.html`：已保存比例与三列市值历史、ETF同日采集、同花顺CSV每周手动导入和0.1%修订门禁、分位计算、风险页和静态预览。
- `.github/workflows/update.yml`, `requirements.txt`, `tests/`：自动更新、依赖和离线测试。
