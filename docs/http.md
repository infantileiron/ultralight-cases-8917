# HTTP 字段

启动前设置 CATALOG_VIEWER_TOKEN、CATALOG_EDITOR_TOKEN 和 CATALOG_PUBLISHER_TOKEN，三个值须各不相同且至少 24 字符。
通过 Authorization: Bearer … 传递凭据。服务监听回环地址时，可直接从同机调用。各角色可用 CATALOG_<ROLE>_ACTOR 绑定稳定业务账号。

| 方法 | 路径 | 输入或作用 |
|---|---|---|
| GET | /healthz | 运行时版本、SQLite 日志模式和当前发布 |
| GET | /v1/profile | 项目场景、查询样例和操作名称 |
| POST | /v1/search | query 对象和可选 observe 布尔值，记录曝光后返回 impression_id |
| POST | /v1/feedback | impression_id、item_id、event |
| GET | /v1/deltas | after、ceiling、limit，游标页只含变更元数据 |
| GET | /v1/releases | 版本、策略摘要和草稿状态 |
| POST | /v1/preview | revision、可选 examples 数组 |
| POST | /v1/ingest | 一个或多个具备 id 和单调 sequence 的 events |
| POST | /v1/stage | policy 对象 |
| POST | /v1/publish | revision、expected_generation、可选校验字段 |
| POST | /v1/rollback | expected_generation、target_generation |
| POST | /v1/operate | command、payload、expected_generation；盘亏登记与重配也经此入口提交 |
| GET | /v1/audit | after |
| GET | /v1/measurements | generation |

## 盘亏与重配

业务操作 `register_shortage` 登记盘亏单，负载含 `reference`（盘亏流水）、`minute` 和 `items`（每项为 `id` 与 `loss`）。
盘亏单一经发布即从可用余量扣减缺片，之后的查配立即反映新余量；同一 `reference` 重放只回读原记录，不重复扣减，换内容必须换流水号。
受影响的是占用了缺片型号、且尚未领用（held/waiting）的预约；这些旧单在重配前暂停领用，其余托衬照常预约，已领用单不参与重配。

业务操作 `reconfigure_bundles` 携带同一 `reference` 对受影响预约做一次性联合重配：

- 按各单原始的箱内净尺寸、戏偶轮廓、允许材质、限重和预算重建可行搭配；
- 先让整单配齐的预约最多，平手时最小化换型号的路线处数，再以换型号量、金额、重量和型号序列兜底，结果确定可复现；
- 配齐的预约回到 held 并保留原到期时间；没配齐的腾空占用进入 `waiting`，原搭配留底在 `previous_allocation`，仍保留原到期时间等待补配；
- 旧单缺少原始尺寸或预算等条件时不自动改配，置 `review_required=true` 交库管核对，原占用不释放且持续暂停领用；
- 同盘亏单重试只回读已确认的归类与搭配，不再次改配。

变更请求需指定 Idempotency-Key。同账号使用相同键重放内容会读回原结果。换内容须换键。
输入错误、未授权、版本冲突分别返回 400、401/403、409。错误响应带 error 和 message。
