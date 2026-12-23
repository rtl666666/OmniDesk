"""Priority checks run before photo resolution, model planning or business operations."""

import re

from security.guards import clean


def urgent(message):
    q = clean(message)
    if re.search(r"起诉|诉讼|法院|律师|法律|索赔|赔偿|12315|消协|仲裁|投诉|维权", q):
        return "legal"
    if re.search(r"太差了|骗人|欺诈|骗子|诈骗|垃圾客服|忍无可忍|气死我|非常失望|差评|太糟糕", q):
        return "emotion"
    q = re.sub(
        r"(?:不用|不要|无需|不必|不想|不需要|别|先不)(?:再|给我|帮我|帮忙|联系|转接|转到|转|找|叫|接通)*(?:人工客服|真人客服|人工|真人|客服)",
        "",
        q,
    )
    # Do not confuse product phrases such as 人工智能音箱 with a service request.
    if re.search(r"人工(?!智能|费|成本|材质|合成)|真人(?!秀)|找客服|转客服|接客服|humanagent", q):
        return "requested"
    return ""


def issue_key(q, intent, oid, models, previous):
    old = previous.get("issue", "")
    if old and (
        urgent(q)
        or re.search("没解决|没用|还是不行|不对|继续|没好|没效果|依然不行|怎么办呢|仍然不行|依旧不行", q)
        and (not oid or oid == previous.get("order_id"))
        and (not models or models == previous.get("models"))
    ):
        return old
    if intent == "product" and not models and not re.search("耳机|充电器|键盘", q):
        return "other:" + clean(q)[:100]
    if intent == "technical":
        topic = (
            "sound"
            if re.search("没声音|无声|声道", q)
            else "connection"
            if re.search("配对|连接|连不上", q)
            else "other"
        )
        intent += ":" + topic
    if intent == "policy":
        from security.guards import strict_topic

        intent += ":" + (
            strict_topic(q) or next((x for x in ("退货", "换货", "发货", "退款到账") if x in q), "other")
        )
    return ":".join([intent, oid, ",".join(models)])


def decide(message, previous, issue, helpful):
    signal = urgent(message)
    if signal:
        return signal
    if previous.get("issue") == issue and helpful is not True:
        if previous.get("ticket"):
            return "existing"
        if previous.get("round", 0) >= 3:
            return "round_limit"
        if previous.get("clarify") and previous.get("round", 0) >= 2:
            return "unclear"
    return ""
