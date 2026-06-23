# PDD Order Helper

这个项目用于辅助有权限的拼多多商家后台账号查询订单/售后信息。它通过本机 Chrome 登录态打开商家后台页面，按本地 Excel 中的订单编号查询订单列表，进入退款/售后详情页，提取售后类型、申请原因、申请说明、退款金额、退货快递公司和退货快递单号等字段，并导出新表。

项目也保留了网络请求监听和 DOM 快照工具，方便页面结构或接口变化时重新定位数据来源。

## 边界

- 只用于自己有权限的店铺账号。
- 不绕过登录、验证码或平台风控。
- 不提交登录态、采集流量、导出结果、Excel 原始表等本地数据。
- PDD 页面结构会变化，自动点击和字段提取需要按实际页面维护。

## 安装

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

脚本默认使用本机已安装的 Google Chrome。

## 目录说明

```text
scripts/
  pdd_refund_export.py   批量读取 Excel，查询退款/售后详情并导出
  pdd_dom_snapshot.py    保存当前 PDD 页面 DOM，并提取订单/退款字段
  pdd_capture.py         用 Playwright 启动 Chrome 并采集请求
  pdd_capture_cdp.py     连接 Chrome CDP，被动监听请求
  summarize_capture.py   汇总采集请求
  analyze_capture.py     分析疑似订单/售后接口

pdd-refund-all           跑默认 Excel 的整表退款详情导出
pdd-refund-export        自定义输入/输出/筛选的退款详情导出
pdd-refund-dom           手动搜索后自动点击退款入口并保存 DOM
pdd-sniff-refund         手动搜索后自动点击退款入口并抓请求
pdd-sniff                被动监听 PDD 请求
pdd-dom                  保存当前 Chrome 中的 PDD 页面 DOM
```

本地运行会产生这些目录，已经被 `.gitignore` 忽略：

```text
.venv/
.profiles/
.chrome-profiles/
captures/
outputs/
```

这些目录可能包含登录态、接口响应、手机号、地址、订单号、快递单号等敏感数据，不要提交。

## 批量导出退款详情

默认整表入口：

```bash
./pdd-refund-all shop01
```

默认读取：

```text
~/Downloads/待处理售后1.xlsx
```

默认要求表里有一列：

```text
订单编号
```

输出位置：

```text
outputs/shop01/refund-details-*.xlsx
outputs/shop01/refund-details-*.csv
```

输出会保留原表字段，并追加：

```text
查询状态
查询备注
售后ID
售后类型
退款状态
退款金额
申请原因
售后申请说明
申请时间
退款成功时间
发货物流公司
发货快递单号
退货快递公司
退货快递单号
快递公司
快递单号
详情页URL
```

试跑前 5 条：

```bash
./pdd-refund-all shop01 --limit 5
```

指定输入和输出：

```bash
./pdd-refund-export shop01 \
  --input ~/Downloads/orders.xlsx \
  --output outputs/shop01/refund-details.xlsx
```

只跑某几个订单：

```bash
./pdd-refund-export shop01 --order-sn <订单编号>
```

重跑结果表里失败的行：

```bash
./pdd-refund-export shop01 \
  --input outputs/shop01/refund-details-xxxx.xlsx \
  --only-status 查询失败 \
  --output outputs/shop01/refund-details-retry.xlsx
```

## 手动 DOM 调试

如果批量脚本某些订单失败，先用手动 DOM 工具确认页面上实际能否查到。

```bash
./pdd-refund-dom shop01
```

流程：

1. Chrome 打开订单页。
2. 你手动输入订单号并查询。
3. 确认列表里能看到退款/售后入口。
4. 回终端按回车。
5. 脚本点击入口并保存详情页 DOM 到 `captures/shop01/dom-*`。

只保存当前打开页面：

```bash
./pdd-dom shop01
```

查看当前 CDP Chrome 标签页：

```bash
./pdd-dom shop01 --list-pages
```

## 请求监听

像抓包工具一样监听 PDD 请求：

```bash
./pdd-sniff shop01
```

专门监听“订单页搜索 -> 打开退款详情”的请求：

```bash
./pdd-sniff-refund shop01
```

采集结果保存在：

```text
captures/shop01/api-calls-*.json
captures/shop01/api-calls-*.csv
captures/shop01/traffic-*.ndjson
```

汇总最近一次采集：

```bash
./pdd-summary shop01
```

分析疑似订单/售后接口：

```bash
./pdd-analyze shop01
```

## 多店铺

店铺用 `shop` 参数隔离：

```bash
./pdd-refund-all shop01
./pdd-refund-all shop02
```

每个店铺会使用独立 Chrome 用户目录：

```text
.chrome-profiles/shop01/
.chrome-profiles/shop02/
```

## 给后续维护者

核心链路在 `scripts/pdd_refund_export.py`：

1. 读取 Excel。
2. 找到 `订单编号` 列。
3. 连接或启动带 CDP 端口的 Chrome。
4. 打开 `https://mms.pinduoduo.com/orders/list?msfrom=mms_sidenav`。
5. 执行页面 JS 填入订单号并点击查询。
6. 在订单列表中点击退款/售后入口。
7. 等待 `aftersales-ssr/detail` 详情页。
8. 使用 `pdd_dom_snapshot.extract_refunds_from_snapshot` 从 DOM 文本提取字段。
9. 写出新的 xlsx/csv。

如果页面改版，优先检查这几段：

- `SEARCH_ORDER_JS`
- `CLICK_AFTERSALE_JS`
- `ORDER_SEARCH_STATE_JS`
- `extract_refunds_from_snapshot`

如果导出结果里 `查询状态=未找到`，通常表示当前店铺/当前订单页条件下没有查到该订单。  
如果 `查询状态=查询失败`，通常是页面交互、详情页打开或 DOM 字段提取需要维护。
