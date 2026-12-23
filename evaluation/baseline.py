"""Explicit intents keep transaction boundaries independent of model output."""

import re
import unicodedata

from rag.policies import is_deadline


def clean(text):
    return re.sub(r"[\s\u200b-\u200f\ufeff]+", "", unicodedata.normalize("NFKC", text)).casefold()


def urgent(message):
    q = clean(message)
    if re.search(r"起诉|诉讼|法院|律师|法律|索赔|赔偿|12315|消协|仲裁|投诉|维权", q):
        return "legal"
    if re.search(r"太差了|骗人|欺诈|骗子|诈骗|垃圾客服|忍无可忍|气死我|非常失望|差评|太糟糕", q):
        return "emotion"
    # Do not confuse product phrases such as 人工智能音箱 with a service request.
    if re.search(r"人工(?!智能|费|成本|材质|合成)|真人(?!秀)|找客服|转客服|接客服|humanagent", q):
        return "requested"
    return ""


def strict_topic(text):
    text = clean(text)
    if re.search(r"隐私|个人信息|个人数据|数据保护|privacy", text):
        return "privacy"
    if re.search(r"退款|退货|退换|换货|退款到账|退钱|退费|运费", text) and re.search(
        r"条款|规则|标准|制度|政策|条件|时限|规定|范围|须知|依据|细则|怎么算|如何计算", text
    ):
        return "refund"
    if re.search(r"保修|质保|三包", text):
        return "warranty"
    if re.search(r"条款|政策|协议", text):
        return "other"
    return ""


def baseline(message):
    q = unicodedata.normalize("NFKC", message).upper()
    orders = re.findall(r"ORD\d{5,16}", q)
    models = list(dict.fromkeys(re.findall(r"(?<![A-Z0-9])[AKC]\d{3,5}(?![A-Z0-9])", q)))
    sku = re.search(r"[AKC]\d{3,5}-\d", q)
    if urgent(q):
        intent = "ticket"
    elif strict_topic(q):
        intent = "policy"
    elif re.search("不要退|不退|别退|不换|不用退|取消退款|取消退货|撤销", q):
        intent = "progress"
    elif re.search("售后进度|退款进度|我的售后|工单", q):
        intent = "progress"
    elif not orders and is_deadline(q) and not re.search("申请|我买|我能|我的", q):
        intent = "policy"
    elif re.search("换货|换一个|退货|退款|能退|申请售后", q):
        intent = "exchange" if "换" in q else "return"
    elif re.search("快递|物流|到哪|发货", q):
        intent = "logistics"
    elif re.search("订单|付款|支付", q) or orders:
        intent = "order"
    elif re.search("故障|连接|连不上|报错|无声|没声音|损坏|坏了|配对|ERROR|无法|怎么用", q):
        intent = "technical"
    elif len(models) > 1:
        intent = "compare"
    elif re.search("有货|库存", q):
        intent = "inventory"
    elif re.fullmatch(r"(你好|您好|在吗|HI|HELLO|谢谢)[!！。？?]*", q):
        intent = "greet"
    else:
        intent = "product"
    return dict(
        intent=intent,
        order_id=orders[0] if orders else "",
        models=models,
        sku=sku[0] if sku else "",
        multiple=len(set(orders)) > 1,
    )
