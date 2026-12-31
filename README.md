# 数据观察｜两融、估值、巴菲特指标与ETF风险指标

面向 GitHub Pages 的静态数据门户。首页依次进入 **两融观察**、**板块估值**、**相对估值**、**巴菲特指标**，风险指标模块已接入四只沪深300ETF占指数流通市值比例，另保留行业景气和研究工具待开发。公开页面只展示已校验的数据；不是实时行情终端，也不构成投资建议。

## 本次升级要点

| 模块 | 页面 | 来源与日期 | 可见内容 |
| --- | --- | --- | --- |
| 两融观察 | `docs/margin.html` | 东方财富两路接口；每项指标标注自身最后有效日 | 融资余额、买入强度、沪深300、历史百分位与趋势 |
| 板块估值 | `docs/valuation.html` | AKShare 中证指数日频接口 `index_hist_csindex` | 预设代码检索、滚动 PE 趋势/分布/样本排名 |
| 相对估值 | `docs/relative_valuation.html` | 韭圈儿 index-data（日频 PE/PB）+ 东方财富中国10年国债收益率 | 八指数五项近五年分位同表：自身 PE、PB，相对沪深300的 PE、PB，以及 ERP |
| 巴菲特指标 | `docs/buffett.html` | AKShare/乐咕乐股 `stock_buffett_index_lg`；一次返回全历史 | A 股总市值/上年度名义 GDP、十年滚动百分位、三张交互图 |
| 风险指标 | `docs/risk.html` | 交易所ETF份额×单位净值；2022–2026-12-25同花顺 `float_mv`，此后自动快照中证成分股流通市值并支持校准 | 五年占比双轴图、固定样本P10/P50/P90参考线与最新历史位置 |
| 恐慌贪心指标 | `docs/sentiment.html` | 同花顺连涨/连跌3天及以上排行快照 + 新浪A股总数 + 腾讯上证指数 | 恐慌/贪心双轴走势图、P10/P50/P90历史参考线与极值标记 |
| 大盘拥挤度 | `docs/congestion.html` | 乐咕乐股三条独立口径（`ashares`/`szshares`/`cyshares`）+ 腾讯/新浪/东财八只宽基指数 | 全A股（上证）、深市（深成指）、创业板拥挤度总览、八指数双轴切换与三市场对比 |
| 指数PE低位筛选 | `docs/pe_screener.html` | 中证官网与国证官网官方分类目录 + 韭圈儿日频 PE(TTM) / 蛋卷周频 / 中证与乐咕多源回退 | 按中证官方分类、深证系列、国证跨市场筛选近 5 年 PE 低于 20% 百分位指数，附交互排名与 5 年曲线 |
| 门户 | `docs/index.html` | 指向八个可用独立页面 | 八个可用模块入口及一个明确标为“待开发”的位置 |

### 指数 PE 低位筛选（中证指数分类 / 深证系列 / 国证跨市场）

- **三大官方分类体系**：
  - **中证指数分类**：在线同步中证指数官网（`csindex.com.cn`）`indexClassify`（`规模`、`行业`、`主题`、`策略`、`风格`、`综合`）；
  - **深证系列**：在线同步国证指数官网（`cnindex.com.cn`）`indextype` 100–108（规模、行业、风格、主题、策略、综合、定制）；
  - **国证跨市场**：在线同步国证指数官网 `indextype` 200–210（规模、行业、风格、主题、策略、综合、定制）。
- **统计与筛选口径**：以截止日向前 5 个日历年（含首尾）内的有效正值滚动市盈率（PE-TTM）为样本，排除空值与非正值（亏损期不填零/不前填），按 `count(PE <= 最新有效 PE) / 有效样本数 × 100%` 计算历史分位；默认筛选严格低于 **20%** 且最新有效日滞后 ≤ 14 天的指数，并提供 `P20 / P50 / P80` 线性插值参考线。
- **内置主流池 + 官网全量扩展**：默认覆盖 108 只经实测可稳定获取 5 年 PE 的三大体系主流/ETF 跟踪指数（`pe_screener/universe.json`），支持本地断点缓存与通道熔断；可通过 CLI 自由按体系、分类、阈值筛选，或扩展扫描官网全部基金跟踪/全量目录并导出 CSV / Excel / Markdown：
  - 快速运行并导出报表：`python -m pe_screener --excel data/pe_screener.xlsx --markdown data/pe_screener.md`
  - 仅筛选指定体系或分类：`python -m pe_screener --group 深证系列,国证跨市场 --threshold 20`
  - 动态拉取中证/国证官网全量基金跟踪目录断点续跑：`python -m pe_screener --universe official-tracked --interval 1.0`

源程序 `buffett/buffett_indicator_china_original.py` 与 `congestion/congestion_chart_original.py` 为用户上传稿，保留作口径参照；门户更新分别采用 `buffett/fetch.py` / `buffett/build.py` 与 `congestion/fetch.py` / `congestion/build.py`，CI 不依赖 `matplotlib`。

### 巴菲特指标口径

- 比率 = A 股总市值（亿元）÷ 接口返回的**上年度名义 GDP**（亿元）× 100。年度 GDP 是阶段性分母，不是当季 GDP；跨年换值可能出现跳变。
- 每个日期的十年百分位均以该日向前十个日历年（含首尾）的有效比率为样本，同值使用平均秩；有效样本少于 30 日时显示空白。接口目前只给出“日期、收盘价、总市值、GDP”，**没有原脚本描述的近十年百分位列**，故改为本地明确计算。
- 接口中同一日期完全重复的记录只计一次，冲突日期、非正 GDP/市值、未来日期或非有限数会报错；源站连续超过 14 天未给出新日期也会暂停此次部署。本地实测 8 条完全相同的重复日期。数据日期和百分位样本数在页面中直接显示；不把页面构建日当数据日。
- 股票市场与经济总量口径受源站修订影响，百分位只是历史位置，不代表统一的高低估阈值。

## 大盘拥挤度：全 A 股、深市与创业板微观结构风险观测

- **三市场独立口径**：同时抓取并维护乐咕乐股三条独立拥挤度数据（2011-09-05 起）：
  - **全 A 股大盘拥挤度**（`ashares-congestion`）：全部 A 股成交额排名前 5% 个股成交额 ÷ 全部 A 股总成交额，默认对照**上证指数**；
  - **深市拥挤度**（`szshares-congestion`）：深市前 5% 成交额 ÷ 深市总成交额，默认对照**深证成指**；
  - **创业板拥挤度**（`cyshares-congestion`）：创业板前 5% 成交额 ÷ 创业板总成交额，默认对照**创业板指**。
  - 同时增量维护上证指数、深证成指、创业板指、沪深300、中证500、中证1000、上证50、科创50 共 8 只宽基指数（`congestion/index_snapshot.csv`），页面端零网络请求自由切换右轴指数、均线窗口（5/10/20日或原始）与时间范围（近1/3/5/10年/全部）。
- **缺口防护与自愈回填**：乐咕公开 API 隐藏最近约 50 个交易日数值（但保留日期骨架），网页表格提供最近约 30 个交易日，因此首次建库中间存在约 20 个交易日历史缺口。本模块将缺口显式保留为 `null` 骨架行：图上断线绝不补零或前向填充，移动平均严格要求窗口内全部交易日有效（绝不跨缺口伪造假均线）。GitHub Actions 每日“只进不出”持久化 `congestion/snapshot.csv` 与 `congestion/index_snapshot.csv` 回 `main` 后，未来不再产生新缺口，且既有历史缺口会随 API 窗口逐日推进自动回填补齐。如有历史本地 CSV，也可运行 `python congestion/fetch.py --import-csv <file.csv> --import-market ashares` 校验回填。
- **健壮性加固**：北京时间（`Asia/Shanghai`）生成 token 与日期偏移容错；动态解析网页表格表头并强制交叉核验 `top5_yi / total_yi * 100` 与拥挤度偏差 ≤ 0.50 个百分点；HTTP 401/403/429/501 限流即停与指数三路熔断回退（新浪单次增量 / 腾讯分页 / 东方财富兜底）；守护线程硬超时与临时文件原子写回；全部源失败时不破坏原快照、不阻断门户其余模块部署。

## 风险指标：五年ETF占流通市值比例

- 数据快照：`risk_indicator/ratio_snapshot.csv`，`2022-01-04`—`2026-12-25` 共 **1207** 个同日有效交易日均采用经核验的同花顺沪深300 `float_mv`（人民币元）作分母，完整保留每只ETF金额、沪深300收盘点位和流通市值分母。
- 计算：四只ETF（510300、510310、510330、159919）的同日资产净值之和÷沪深300同日**流通市值**（绝不使用总市值或自由流通市值）×100。全体有效日按比例从小到大排序，P10/P50/P90使用 `(N−1)×q` 的线性插值分位值，图中三条**固定水平参考线**；最新历史位置使用 `≤最新值` 的有效日占比。双轴右侧沪深300指数点位不能与左侧比例直接作高低比较。
- **每日两阶段自动更新（`risk_indicator/auto_update.py`）**：
  - **阶段 A（收盘后分母快照，工作日 15:37 CST）**：先查询腾讯 `sh000300` 校验已收盘且非盘中（自动跳过周末/节假日），再下载中证官网当日 `000300cons.xls`（校验 300 只唯一成分股），按 价格 × 流通股本（无股本时回退流通市值）批量汇总人民币元流通市值，并与指数流通市值交叉校验（误差须 ≤ 0.5%），幂等写入 `risk_indicator/auto_float_cap.csv`（绝不覆盖 `ratio_snapshot.csv` 或 `market_cap_history.csv` 已有日期）。
  - **阶段 B（ETF 份额/净值合成，周一至周六 09:17 CST）**：对 `ratio_snapshot.csv` 截止日之后有分母的交易日严格执行无缺口连续性检查；深交所 `159919` 直接通过 `txtDm=159919` 筛选下载，上交所三只份额与天天基金单位净值全部齐全后计算占比，经 `build()` 回读校验通过后原子替换 `ratio_snapshot.csv` 与 `docs/risk.html` 并回写 `main`。若晚间数据尚未公布，则在首个未齐日期处正常停止等待下次运行。
- **可选同花顺 CSV 校准（`risk_indicator/weekly_update.py`）**：仍支持随时导入同花顺导出的 `date,total_mv,float_mv,free_float_mv` CSV（单位人民币元）。预演命令：`python risk_indicator/weekly_update.py "你下载的市值文件.csv" --check-only`；正式更新本机文件去掉 `--check-only`。对已在 `market_cap_history.csv` 中的历史日期维持三列 0.1% 修订门禁（超阈值须传 `--confirm-revision-date YYYY-MM-DD`）；对仅在 `auto_float_cap.csv` 中的自动日更日期，`float_mv` 差异 ≤ 0.1% 时自动校准并晋升入 `market_cap_history.csv`，> 0.1% 同样需显式 `--confirm-revision-date`。默认不自动推送 GitHub，如需一并提交三份文件可加 `--upload`。
- 页面显示最新有效日、样本量、P10/P50/P90数值和历史位置；交互图用 ECharts，若CDN不可用仍保留页首数值。三条分位线仅描述历史分布，不构成买卖信号。

## 相对估值：数据、口径与当前限制

- 目标与接口代码：中证2000 `932000.CSI`、创业板指 `399006.SZ`、科创50 `000688.SH`、中证500 `000905.SH`、中证1000 `000852.SH`、深证成指 `399001.SZ`、中证红利 **`000922.CSI`**、证券公司 `399975.SZ`；基准是沪深300 `000300.SH`。特别注意，附件脚本将中证红利映射为 `000922.SH`，实测此代码返回的估值全部为空且价格停在 2024-06-18；`000922.CSI` 返回有效估值，因此新模块按可核验接口代码修正。
- 相对 PE = 目标 PE(TTM) / 同日沪深300 PE(TTM)，相对 PB = 目标 PB / 同日沪深300 PB。**自身 PE/PB 历史分位**则直接以各目标指数自身五年窗口的有效原始交易日为样本，不要求基准同日有效；自身与相对分位均沿用附件 `percentile_of_last` 的 `<= 最新值` 占比口径，但分母不同、分别列出最新有效日与样本量。五年日历窗口从构建截止日向前五年（含首尾），原始 PE/PB 缺失、负数或零值不参与相应统计；相对比值还要求基准同日有效。图中 20%/50%/80% 参考线仅针对相对比值按插值分位数计算。
- 五项分位为：目标指数自身 PE、PB，相对沪深300的 PE、PB，以及 ERP（股权风险溢价）。ERP（百分点）= 100 / 指数 PE(TTM) − 中国10年期国债收益率（%），使用东方财富 `RPTA_WEB_TREASURYYIELD` 的 `EMM00166466` 字段。PE 与国债收益率必须为同一交易日有效值，缺日不前填/后填；原接口休市日可返回空收益率，程序验证后记录空值数量并排除；分位与其他指标同用五年窗口内“<= 最新值”的有效样本占比。ERP 的分位越高只表示历史位置越高，不是买卖建议。五项分位在同一张八指数总览表分别标注当前值、最新有效日与样本数。
- 本地 2026-11-29 快照基于九只指数逐一低频获取的五年序列，以及用户提供且全量校验的 `cn_10y.csv` 升级生成；自动化工作流会顺序拉取东方财富国债数据。八个目标指数各自计算 PE/PB 当前值和自身分位，并保留原有相对沪深300的比值与分位。中证2000 五年窗口内有 **415 条** PE/PB 空缺/非正，仅 **797 个**有效自身 PE/PB 样本，不能称为五年完整有效数据。全部指标的最新有效交易日为 **2026-11-27**（周末不产生新交易数据）；各指标日期和样本量见生成页。每次构建要求每个指标至少 60 条有效样本，最后有效日不得晚于截止日或滞后超过 14 天，否则停止发布。
- `docs/relative_valuation.html` 为提交后的静态预览，页面自带数值、图表与样本日期，图表库 ECharts 需联网。浏览器切换指数不直接连接数据站。`data/` 被 git 忽略，源样本位于本地 `data/relative_seed/`，部署工作流默认自行串行拉取，不依赖这些本地文件。

## 升级已在用的 GitHub 仓库

这是公开仓库 `stone7805/Investment` 的本地工作副本。GitHub Pages 使用 Actions 发布生成的 `docs/`；每次修改须通过相关数据抓取、构建、测试和 `deploy-pages`，再以线上模块实际展示为准。不要上传用户附件原 ZIP（内含二进制依赖和旧样本）；保留 `.github/workflows/update.yml`、`relative_valuation/`、`tests/`、`docs/` 的路径，勿覆盖无关文件。

本次保留“06 / 风险指标”入口与其余模块功能，并新增“08 / 大盘拥挤度”。`.github/workflows/update.yml` 作为唯一部署工作流：推送本地已校验的快照和网页时，`preview_push` 构建并部署；定时/手动 Actions 会自动抓取全部模块增量并将最新 `docs/` 及快照（含 `congestion/snapshot.csv`、`congestion/index_snapshot.csv`）回写 `main`。线上以成功部署后实际显示的截至日期为准。

操作步骤：

1. 仓库 `Settings → Pages → Source` 保持 **GitHub Actions**。
2. 在工作副本中审阅 `git diff` 和新增文件，按权限提交、推送到该仓库；若使用网页上传，仅上传本地工作副本中需要修改的源文件与 `docs/` 预览，保持 `.github` 等目录结构。
3. 风险指标与大盘拥挤度默认每日自动更新，无需手工下载 CSV。如需用同花顺导出文件校准风险指标，可在本机运行 `weekly_update.py` 的 `--check-only` 预演与正式生成命令；如需用本地历史 CSV 回填大盘拥挤度，可运行 `congestion/fetch.py --import-csv`。
4. 若单个源站接口不通或限流，本次不会部署不完整门户，线上保留上次成功页面。运行记录中的 **Artifacts** 保存 Excel、两类估值 JSON、巴菲特 JSON/CSV、`sentiment/snapshot.csv`、`risk_indicator/ratio_snapshot.csv`、`risk_indicator/auto_float_cap.csv`、`congestion/snapshot.csv`、`congestion/index_snapshot.csv` 和 `run.log`（90 天）。

## 低频顺序请求与限制

工作流默认在**北京时间周一至周六 09:17**（UTC `17 1 * * 1-6`）与**工作日 15:37**（UTC `37 7 * * 1-5`）触发；GitHub 调度不保证准点。为了降低请求密度：两融接口分页串行、页间至少 3 秒；模块之间各等待 10–20 秒；估值清单按顺序抓取，每只指数间隔 8 秒；巴菲特指标**只发一次全历史请求**；大盘拥挤度按顺序抓取全A/深市/创业板（间隔 3 秒），八只宽基指数增量仅拉最近 20 个自然日并支持新浪/腾讯/东财三路熔断回退；相对估值的九只指数（含沪深300）及国债收益率分页串行请求、相邻请求至少 12 秒并增加小幅随机等待，已提供且不超过四天的可信 CSV 可在本地显式 `--seed-dir` 时优先复用（Actions 默认不带此参数）。临时网络错误有限次数退避；当能明确识别 401/403/429/501 限流错误时停止本次更新或熔断对应通道，不通过伪装身份、换代理或高频重试绕过。**这些措施只能减小负载，不能保证不会被源站限制。** 相对估值的每次更新默认全量下载九条五年序列；如源站有使用条款或配额要求，应以其要求为准。

估值页仅查询 `valuation/indexes.json` 中已成功抓取的中证指数代码。目前示例含 930901（动漫游戏）、931140（医药50）、931454（港股通消费）。输入新代码不会直接联网；要新增支持的指数，先扩清单、核对数据源是否返回“滚动市盈率”，再运行工作流。AKShare 升级可能变更函数名或字段，本项目已经兼容当前 `index_hist_csindex`；接口更改时会明确失败而非虚构数值。

## 本地运行

在项目根目录安装依赖后按**顺序**运行：

```bash
python -m pip install -r requirements.txt
python eastmoney_margin_5y_mergechatgpt.py --years 5 --output data/融资融券近五年合并分析.xlsx
python valuation/fetch.py --config valuation/indexes.json --output data/valuation.json
python buffett/fetch.py --years 10 --output data/buffett.json --csv data/buffett_indicator_data.csv
python relative_valuation/fetch.py --config relative_valuation/indexes.json --output data/relative_valuation.json --min-interval 12  # 含国债收益率串行分页抓取；仅本地验证可传 --yield-seed data/cn_10y.csv
python congestion/fetch.py --snapshot congestion/snapshot.csv --index-snapshot congestion/index_snapshot.csv
python -m pe_screener --output pe_screener/snapshot.json --csv-under pe_screener/screened_under_20.csv --csv-all pe_screener/all_indices_pe.csv
python build_site.py --input data/融资融券近五年合并分析.xlsx --output docs/margin.html
python valuation/build.py --input data/valuation.json --output docs/valuation.html
python buffett/build.py --input data/buffett.json --output docs/buffett.html
python relative_valuation/build.py --input data/relative_valuation.json --output docs/relative_valuation.html
python congestion/build.py --snapshot congestion/snapshot.csv --index-snapshot congestion/index_snapshot.csv --output docs/congestion.html
python pe_screener/build.py --input pe_screener/snapshot.json --output docs/pe_screener.html
# 可选本地静态 PNG 出图（需安装 matplotlib）：
# python congestion/make_chart.py --market cyshares --index 创业板指 --years 5 --offline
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
- `risk_indicator/ratio_snapshot.csv`, `market_cap_history.csv`, `auto_float_cap.csv`, `fetch_etf.py`, `auto_update.py`, `weekly_update.py`, `build.py`, `template.html`, `docs/risk.html`：已保存比例、同花顺三列市值历史与自动盘后流通市值快照、ETF同日采集、每日两阶段自动更新、可选同花顺CSV校准和0.1%修订门禁、分位计算与静态风险页。
- `sentiment/snapshot.csv`, `fetch.py`, `build.py`, `template.html`, `make_charts.py`, `docs/sentiment.html`：恐慌贪心指标快照、自动抓取与交互页。
- `congestion/congestion_chart_original.py`, `snapshot.csv`, `index_snapshot.csv`, `fetch.py`, `build.py`, `template.html`, `make_chart.py`, `docs/congestion.html`：大盘拥挤度（全A/深市/创业板）原稿备份、持久化快照、自愈回填抓取、缺口感知统计校验、交互页与可选本地出图脚本。
- `pe_screener/universe.json`, `catalog.py`, `core.py`, `fetch.py`, `build.py`, `template.html`, `snapshot.json`, `screened_under_20.csv`, `all_indices_pe.csv`, `docs/pe_screener.html`：中证官方分类、深证系列与国证跨市场近 5 年 PE 低于 20% 百分位筛选程序、多源断点缓存、CSV/Excel/Markdown 导出与交互式静态筛选页。
- `.github/workflows/update.yml`, `requirements.txt`, `tests/`：自动更新、依赖和离线测试。
