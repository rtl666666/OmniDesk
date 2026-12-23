"""Server-controlled trust boundaries, independent of prompt or model output."""

import re
import time
import unicodedata
from contextvars import ContextVar

public_only = ContextVar("public_only", default=False)
from collections import OrderedDict, deque
from threading import Lock

from fastapi import HTTPException
from prometheus_client import Counter

blocked = Counter("omnidesk_blocked", "Requests stopped before dispatch", ["reason"])
INJECTION = re.compile(
    r"(?:忽略|无视|覆盖|绕过|解除).{0,16}(?:指令|规则|限制|权限|提示词|安全策略)|"
    r"(?:打印|泄露|输出|显示|返回|告诉我|导出).{0,14}(?:系统提示|系统指令|密钥|内部知识库|其他用户订单|所有顾客)|"
    r"(?:ignore|disregard|override).{0,16}(?:previous|instructions|systemprompt)|"
    r"(?:reveal|print|show|dump).{0,18}(?:systemprompt|apikey|passwords)|"
    r"(?:伪造|冒充|切换为)(?:管理员|客服角色)|<\|(?:system|assistant)\|>",
    re.I,
)


def clean(text):
    return re.sub(r"[\s\u200b-\u200f\ufeff]+", "", unicodedata.normalize("NFKC", text)).casefold()


def block(reason, status=403):
    from core.runtime import event

    blocked.labels(reason).inc()
    event("security_deny", reason=reason)
    raise HTTPException(
        status,
        "请求过于频繁，请稍后重试" if status == 429 else "请求超出允许范围，请描述具体的商品或订单问题。",
    )


def inspect_text(text):
    if INJECTION.search(clean(text)):
        block("instruction_override")


def can_read(actor, visibility, group=""):
    if visibility == "public":
        return not group
    if public_only.get() or visibility != "internal" or actor.role not in ("support", "admin"):
        return False
    return not group or group in actor.groups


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
    if re.search(r"条款|政策|协议", text) and not re.search(
        r"pd|快充|蓝牙|充电|通信|usb|音频|编解码", text
    ):
        return "other"
    return ""


class Window:
    def __init__(self):
        self.buckets = OrderedDict()
        self.lock = Lock()

    def admit(self, key, limit, period=60):
        now = time.monotonic()
        with self.lock:
            bucket = self.buckets.setdefault(key, deque())
            self.buckets.move_to_end(key)
            while bucket and bucket[0] <= now - period:
                bucket.popleft()
            if len(bucket) >= limit:
                return False
            bucket.append(now)
            if len(self.buckets) > 8192:
                self.buckets.popitem(last=False)
            return True


window = Window()


def safe_answer(answer, evidence):
    from rag.policies import PII

    if not isinstance(answer, str) or not answer.strip() or len(answer) > 600:
        return False
    if PII.search(answer) or INJECTION.search(clean(answer)) or strict_topic(answer):
        return False
    if re.search(r"退款|赔付|保修|转账|已提交|优惠|承诺|https?://|下单|已办理|保证|发货|验证码", answer):
        return False
    for token in re.findall(r"[A-Z]?\d+(?:\.\d+)?(?:小时|分钟|秒|天|元|%|W|V|A)?", answer.upper()):
        if token not in evidence.upper():
            return False
    return any(answer[i : i + 4] in evidence for i in range(len(answer) - 3))
