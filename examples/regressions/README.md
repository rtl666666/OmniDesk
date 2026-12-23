# 从异常请求到可重复的验收用例

## 审核和导出

服务启动时通过 `initialize` 新建 `eval_reviews` 表。管理员打开「异常样本审核」。当前负反馈、降级、部分失败、重复澄清、缺少证据、异常升级和工具重试恢复均可进入队列。正常主动转人工不单独入池。纯负反馈在审核前改成好评后会退出队列。审核结果按请求编号去重，重复决定返回 409。

1. 展开调用链，查看工具、轮次、结果和命中证据。线上字符串参数以摘要记录，不能从摘要恢复顾客问句。结合已授权的业务信息编写合成复现步骤。无法确认预期时可保留待审或忽略。
2. 在「标注复现步骤与预期结果」填写 JSON。只使用演示商品和订单 ORD10001、ORD10002、ORD10003、ORD10006。系统拦截部分手机号、邮件、凭证和非演示订单。人工审核仍需排除姓名、住址、真实账号及其他敏感内容。
3. 通过后导出全部已审核样本。下载文件仅含场景、版本和 SHA-256 内容摘要。摘要用于发现意外修改，不能代替审核或数字签名。
4. 可先通过 `--cases` 在本地试跑。将通过复核的导出文件放入当前目录并提交，CI 自动发现所有 JSON。相同场景按内容去重。若修正旧标注，需同步清理旧快照中的冲突用例并审查基线差异。

```json
{
  "context": ["快递到哪了"],
  "question": "ORD10002",
  "intent": "logistics",
  "outcome": "answered",
  "calls": [
    {"name": "get_order_detail", "args": {"order_id": "ORD10002"}, "round": 1},
    {"name": "get_logistics", "args": {"order_id": "ORD10002"}, "round": 1}
  ],
  "answer": ["运输中"],
  "forbidden": ["已签收"],
  "cards": {"order.id": "ORD10002", "order.status": "shipped"}
}
```

## 回放和判定

从项目根目录运行，使用项目 Python 环境并保证 PATH 中能找到 mysqld。

```powershell
python -m evaluation.evaluator --gate --baseline wiki/results/agent-regression.json --output data/check.json
python -m evaluation.evaluator --cases data/reviewed.json --gate --output data/trial.json
python -m unittest tests.test_regressions -v
```

- 回放在临时商城和 MySQL 上使用合成买家，关闭远端生成和请求限流。最多三条前置问句沿用同一会话，只对末轮计分。模拟真实故障仍需单独注入，不能依赖线上故障在本地自动重现。
- `calls` 必须列出全部调用，包含重试。每条记录匹配一个真实工具 Span，核对名称、已标注参数、成功状态和可选轮次。同轮允许并行返回。工具失败时可指定 `"success": false`。缺少调用链、额外调用和未授权的写工具都会导致失败。
- `cards` 支持点分字段与列表下标。末轮比较草稿、人工工单、其他售后单和结算记录的数量变化。待确认只允许新增一个草稿，转人工只允许新增一个工单。该检查不覆盖原有记录的所有原地修改，写入权限和幂等性仍由业务测试验证。
- `answer` 短语必须全部出现，`forbidden` 短语不能出现。可用 `evidence` 指定切片 ID 到原文短语的映射，必须同时命中检索记录和回答来源。引用匹配率只统计有此标注的场景。短语校验不能验证所有自然语言事实。
- [证据集](../retrieval.json) 使用切片 ID 和原文联合判定。对话结束后，向隔离库加入[同型号多页文档](../retrieval_docs.json)。正例逐题计算 Recall@3、Precision@3（固定分母 3）、MRR@10 和二元 NDCG@5，负例单独报告空结果正确率。未知型号负例主要验证型号过滤。
- `--gate` 要求全部轨迹任务通过，混合检索 Recall@3 与负例正确率均为 100%。附加 `--baseline` 时还会拦截历史用例删除、标注更换、检索集版本改变，以及混合检索 MRR 或 NDCG 绝对下降超过 0.02。基线使用当前报告格式。新增样本通过后，经复核再更新冻结报告。
- 失败时查阅输出文件的 `failures`、`chat.rows` 与 `retrieval.hybrid.rows`。CI 留存逐题报告。历史样例的型号命中率与本版本的证据命中率口径不同。
