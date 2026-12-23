# OmniDesk 多模态电商客服及售后协同系统

用一个数码商城演示从图片咨询、订单核对到人工审核的客服流程。商品和交易数据均为合成数据。申请、审核、撤销、模拟退款和工单记录会写入数据库，不连接真实商户、支付网关或物流商。

[意图识别与执行评测](wiki/意图与执行评测.md) · [上线审查及复现结果](wiki/上线审查.md) · [安全设计、升级规则和监控手册](wiki/安全与运营.md) · [验证报告](wiki/验证记录.md)

管理员在同一知识库选择生成式或原文直出。可以分别发送「隐私条款」「退款标准」「真人」体验政策原文和优先转人工。模板和授权范围在服务端校验。订单查询使用商城接口。

![顾客提交换货申请](wiki/screens/buyer.png)

## 本机持久版

在当前目录双击 **Start-OmniDesk.cmd**，等待启动完成后打开 [本机服务台](http://127.0.0.1:8000)。按 Ctrl+C 正常关机，关闭窗口前等待数据库退出。新进程会复用本目录中的 MySQL 订单、账号、工单和知识资料。初次载入模型可能需要几分钟，默认只在本机运行，启用了 BGE-M3、CLIP、OCR 和本地 Chroma。聊天短期记忆在进程内，重启后清空。

| 登录账号 | 查看初始密码 |
|---|---|
| buyer | .env.demo 中的 SHOP_DEMO_PASSWORD |
| admin | .env.demo 中的 OMNIDESK_ADMIN_PASSWORD |
| support | .env.staff 中的 SHOP_SUPPORT_PASSWORD |
| review | .env.staff 中的 SHOP_REVIEW_PASSWORD |

密码只在数据库第一次初始化时生效。请直接在本机文本编辑器打开配置文件，勿截图或外传。

### 在 PowerShell 中启动

```powershell
.\Start-OmniDesk.cmd
```

- 加 --light 仅使用轻量检索，仍复用同一个持久数据库。
- 加 --llm 才启用 .env 中的外部聊天模型。可能产生调用费用、传递查询和知识片段，请只使用模拟资料。
- 加 --port 8100 可改网页端口。加 --check 执行本地登录、订单和图文检索自检后退出。
- .venv 是独立 Python 环境，requirements-local-lock.txt 记录此次安装的版本。models 下是本地模型文件。模型和库均无需从旧工作区读取。
- data/mysql 存放本机专属 MySQL 库，data/private 存放本地数据库凭据。data/shop-index 是当前知识索引。data/chroma 是从原目录带来的旧向量库副本，仅留存，未并入现行知识库。
- 使用已安装的 Python 3.11 和 mysqld。独立数据库监听随机回环端口，不连接本机常驻数据库。Windows 中文路径通过当前用户目录中的目录联接映射，实际数据仍在本目录。Docker 部署使用独立卷。
- 本文件夹含密钥与私有数据，请勿整体打包上传。迁移或备份应先正常关机，并妥善保管 data/private 与配置文件。环境和配置已加入版本控制、Docker 构建的排除规则。

## 隔离的临时演示

以下命令用于临时测试，退出后自动清理临时数据库。日常使用请选择上面的持久版。

在项目根目录使用 Python 3.11。已有 `.venv` 环境时可直接运行演示，首次解压请先执行下方环境安装步骤。本机安装的 MySQL 需能通过 PATH 找到 `mysqld`，测试使用 MySQL 8.4 或更新版本的可执行文件，无需现有数据库账号。

```powershell
.\.venv\Scripts\python.exe -m tools.demo --models
```

打开 [本地服务台](http://127.0.0.1:8000)。等待控制台提示启动完成，按控制台显示的随机口令分别登录。可通过 `--port 8100` 改端口。轻量模式用 `python -m tools.demo`，不加载语义模型。

演示进程只监听本机，启动独立临时 MySQL，用进程内 HTTP 传输调用同一套商城 API。正常 Ctrl+C 退出后，临时数据随之清理。不要将演示口令或私人资料带入共享环境。

| 账号 | 可以体验的操作 |
|---|---|
| buyer | 对比商品、上传图片、选订单、查询物流、确认退换、查看工单 |
| support | 接单、要求补充资料、回复、审核、确认收货、模拟完成 |
| admin | 知识上传和发布、失败重试、评测报告、Trace、规则审核、整理 FAQ |
| review | 第二名审核管理员，用于复核其他管理员提交的政策 |

### 换一台机器

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m tools.demo
```

使用本地模型时额外安装 `requirements-models.txt`。通过 `BGE_PATH` 和 `CLIP_PATH` 指向可信完整权重目录，也可使用现有 Hugging Face 缓存中的 BAAI/bge-m3 和 openai/clip-vit-base-patch32。启动参数 `--models` 使用本地权重、内存 Chroma 和离线推理，不需要聊天模型密钥。请使用与本机硬件相符的 PyTorch 和 torchvision 构建。

## 五分钟演示

1. 顾客问「对比 A100 和 A200」，再问「A100 连不上蓝牙」。展开引用，查看说明书和图示。
2. 保存 [样例键盘](http://127.0.0.1:8000/catalog/K100.png)，作为图片上传，检查候选型号。输入「查物流」，选择 ORD10002。ORD10003 是未付款订单，ORD10004 属于另一位顾客。
3. 输入「A100 ORD10001 左耳没声音，想换一个」。系统并行查询本人订单和使用手册，检查 SKU 及购买时的约定，显示 10 天前签收、15 天退换期限、实付 299 元。可以随问题附图。
4. 点击确认，记录申请编号。第二个浏览器会话用 support 接单，依次同意寄回、确认收货、模拟完成。顾客从「我的售后」查看结果。重复点击同一确认只会生成一条记录。
5. 顾客发送「人工」或「真人」直接建立优先工单，无需再次确认。客服要求补充说明后，顾客回到详情补充，客服回复并关闭。管理员可编辑脱敏 FAQ 候选，仍需审核发布。
6. 管理员在「商品知识库」上传资料、预览分块、审核和检索。进入 [售后规则审核台](http://127.0.0.1:8000/quality/console) 单独登录，按 [同题回归演示](wiki/Quality-Comparison.md) 将耳机退货期限从 15 天改为 20 天。旧订单继续使用下单快照。

### 新增体验

- 输入「不用转人工，查 ORD10002 物流」，再试「查 ORD10002 物流，同时对比 A100 和 A200」。[复合问题界面](wiki/screens/combined.png)
- 新建演示库中，输入「ORD10006 A200-0 申请退货1件」，核对金额后确认。模拟渠道可在商城进程配置 SHOP_SIMULATE_CHANNEL_DOWN=1 测试中断。正常演示请保持关闭。[按件退款界面](wiki/screens/partial.png)
- 管理员可复核敏感资料、分派工单、查看异常并重放失败投递。[分派工作台](wiki/screens/queues.png)
- 旧版库会补充业务表和资料作者字段，原有整数金额列升级为 DECIMAL(18,2)。不会重新生成已有样例订单。升级前请备份，旧敏感资料如缺少作者信息，应使用新版本号重新提交。

## 分服务部署

```powershell
python tools/init_mysql.py
docker compose config --quiet
docker compose up -d --build --wait
```

Compose 项目名为 `omnidesk-shop`。旧版用户若要沿用原有卷，请先备份，使用原 Compose 项目名加 `-p` 指定原项目。新的项目名默认创建独立数据卷。独立商城、账号和知识库分别使用商城 MySQL 与客服 MySQL，短期记忆使用 Redis。默认仅向本机发布 8000。使用 `docker compose --profile monitor up -d` 增加本机 Prometheus、Grafana、Alertmanager 和 Jaeger，OTLP 配置见[监控手册](wiki/安全与运营.md)。需要独立政策评测进程时运行 `docker compose -f docker-compose.yml -f compose.quality.yml up -d --build`。

首次初始化生成缺失的本地配置，已有配置不会被重置。账号库使用 `.env.mysql`、`.env.mysql.root`，商城库使用 `.env.shop`、`.env.shop.root`，内部服务认证使用 `.env.gateway`。顾客和管理员初始密码在 `.env.demo`，客服与复核管理员初始密码在 `.env.staff`。口令仅首次创建账号时生效。这些文件不能提交。不要把旧环境中的业务数据卷直接作为商城测试库。

### 能力开关

| 配置 | 行为 |
|---|---|
| 默认 | 明确意图路由，按业务规则选择工具，BM25 倒排索引、多查询融合、RapidOCR、商品目录颜色与轮廓匹配 |
| LOCAL_CHROMA=1 | 开启 Chroma 语义检索。优先 BGE_PATH，其次 OMNIDESK_EMBED_URL，均未设置时使用 Chroma 默认模型，首次可能下载权重 |
| CLIP_PATH | 商品图片相似度与文本到图示检索。更换视觉模型后需重新摄取相应资料 |
| ENABLE_LLM=1 | 同时配置 ANTHROPIC_API_KEY、ANTHROPIC_MODEL，可选 ANTHROPIC_BASE_URL。模型可在受限范围选择只读工具、重排并根据原文回答普通问题，失败时回退本地逻辑 |
| VISION_URL、VISION_MODEL、VISION_KEY | 配置兼容聊天接口的完整地址。顾客逐次勾选授权才会调用外部视觉服务，管理员公开资料需额外设置 DOCUMENT_VISION=1 |
| OMNIDESK_R2R_URL、OMNIDESK_R2R_KEY、OMNIDESK_R2R_COLLECTIONS | 规则对照实验，详见 [质量工作台](wiki/OmniDesk-Quality.md) |

实际服务进程读取环境变量。Compose 顶层环境变量映射见 docker-compose.yml。扩展模型需安装可选依赖、向容器挂载权重并传入对应路径。仅在受控环境使用外部服务，云端模型可能接收查询文字与候选知识片段。订单和审批不交给模型执行。

## 验证

```powershell
python -m unittest discover -s tests -v
python -m evaluation.evaluator --gate --baseline wiki/results/agent-regression.json --output data/offline.json
python -m evaluation.evaluator --models --output data/models.json
python -m tools.quality_lab check examples/returns.json
```

浏览器检查需额外安装 playwright，Windows 已有 Edge 时设置 `$env:BROWSER_CHANNEL="msedge"`，运行 `python -m tests.browser_smoke`。这些测试启动临时 MySQL，使用随机端口。报告和输入见 [实测记录](wiki/验证记录.md)。管理页展示随项目保存的样例报告，重新评测时可将输出指定到 wiki/results。

### Agent 轨迹、证据与异常回归

管理员进入「异常样本审核」查看负反馈和异常调用，核对 Trace 后填写脱敏复现步骤。导出的已审核 JSON 放入 `examples/regressions/` 后，下一次评测与 CI 会自动加载。评测使用临时 MySQL，核对工具参数、轮次、业务卡片、写入数量及引用证据。详见 [回归操作手册](examples/regressions/README.md) 和 [冻结的离线基线](wiki/results/agent-regression.json)。

## 项目导航

- [架构及接口边界](wiki/架构图.md) · [演示与简历表述](wiki/简历包装.md) · [API 文档](http://127.0.0.1:8000/docs)
- [订单与售后](commerce/service.py) · [角色编排](agents/agent_orchestrator.py) · [工具定义](tools/operations.py)
- [文档摄取](rag/ingest.py) · [混合检索](rag/knowledge_base.py) · [凭证与图片搜索](multimodal/media.py)
- [人工客服](wiki/screens/staff.png) · [知识预览](wiki/screens/catalogue.png) · [手机布局](wiki/screens/mobile.png)

### 演示范围

四个核心型号有插图与手册，其他商品用于规模测试。图片示例由代码绘制。匹配结果供人确认，无法认定损坏责任。人工协同通过异步工单处理，状态按需刷新。聊天 SSE 发送状态、已核验的回答行和最终卡片。默认没有云端生成、自动付款、真实退货物流或跨会话用户画像。用本地沙箱演示时只上传模拟材料。
