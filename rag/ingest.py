"""Published chunks are immutable. Each job has an expiring, fenced worker lease."""

import base64
import hashlib
import io
import json
import math
import os
import re
import time
import zipfile
from collections import Counter, defaultdict
from pathlib import Path
from uuid import uuid4

from fastapi import HTTPException

from commerce.seed import BASE, picture
from multimodal.media import decode, describe, png, vector
from rag.knowledge_base import KnowledgeBase, tokenize
from security.guards import inspect_text, strict_topic


def expand(q):
    out = [q]
    for pattern, terms in [
        (r"连不上|配对|连接失败", "蓝牙配对 重置"),
        (r"没声音|无声", "音量 声道 故障"),
        (r"电量|续航", "电池 续航 小时"),
    ]:
        if re.search(pattern, q):
            out.append(q + " " + terms)
    return out[:3]


def build_sparse(docs):
    post = defaultdict(dict)
    lengths = {}
    for k, c in docs.items():
        tokens = Counter(tokenize(c["title"] + " " + c["content"]))
        lengths[k] = sum(tokens.values())
        for term, n in tokens.items():
            post[term][k] = n
    return post, lengths


def rank_sparse(q, allowed, index):
    post, lengths = index
    scores = Counter()
    avg = sum(lengths[k] for k in allowed) / max(1, len(allowed)) or 1
    for term in sorted(set(tokenize(q))):
        hits = post.get(term, {})
        keys = allowed.intersection(hits)
        idf = math.log((len(allowed) + 1) / (len(keys) + 0.5))
        for k in keys:
            tf = hits[k]
            scores[k] += idf * tf * 2.5 / (tf + 1.5 * (0.25 + 0.75 * lengths[k] / avg))
    return sorted(scores, key=lambda k: (-scores[k], k))


def chunk(title, model, version, visibility, content, page=1, expires=0, im=None):
    item = dict(
        title=title,
        source=title,
        model=model,
        version=version,
        visibility=visibility,
        answer_mode="generative",
        access_group="",
        topic="",
        content=content,
        page=page,
        expires=expires,
    )
    if im is not None:
        item.update(image=base64.b64encode(png(im)).decode(), visual=vector(im).tolist(), has_image=True)
    return item


def examples(engine):
    with engine.begin() as db:
        if os.getenv("SHOP_DEMO_PASSWORD"):
            for topic, title, text in [
                (
                    "privacy",
                    "隐私条款.md",
                    "模拟商城隐私条款\n订单信息用于核对本人交易。售后图片仅供本人及授权处理人员查看，不加入公共商品知识库。",
                ),
                (
                    "refund",
                    "退款标准.md",
                    "模拟商城退款标准\n退货申请经审核及收货确认后，按该商品实际支付金额模拟退款。重复申请不重复退款。本商城不发生真实资金划转。",
                ),
            ]:
                key = hashlib.sha256(("demo-policy-" + topic).encode()).hexdigest()
                doc = chunk(title, "", "demo-v1", "public", text)
                doc.update(topic=topic, answer_mode="extractive")
                db.exec_driver_sql(
                    """INSERT IGNORE INTO shop_docs(id,title,model,visibility,stage,version,chunks,updated,answer_mode,topic)
                    VALUES(%s,%s,'','public','published','demo-v1',%s,-1,'extractive',%s)""",
                    (key, title, json.dumps([doc]), topic),
                )
        for m, t, c, s, _ in BASE:
            title = f"{m} {t} · 操作手册"
            content = s
            if c == "耳机":
                content += "。蓝牙连接失败时，长按配对键 5 秒，删除旧配对记录后重新连接。单侧无声请检查左右声道平衡和音量，再重置配对。"
            if c == "键盘":
                content += "。按键无响应时请更换 USB 端口并检查连接线。"
            if c == "充电器":
                content += "。仅支持兼容协议的设备，外壳破损请停止使用。"
            key = hashlib.sha256(title.encode()).hexdigest()
            if db.exec_driver_sql("SELECT 1 FROM shop_docs WHERE id=%s", (key,)).first():
                continue
            chunks = [chunk(title, m, "1", "public", content, 1, im=picture(m))]
            db.exec_driver_sql(
                "INSERT IGNORE INTO shop_docs(id,title,model,visibility,stage,version,chunks,updated) VALUES(%s,%s,%s,'public','published','1',%s,0)",
                (key, title, m, json.dumps(chunks)),
            )


def pages(name, raw):
    ext = Path(name).suffix.lower()
    if ext in (".jpg", ".jpeg", ".png", ".webp"):
        yield 1, "", decode(raw)
    elif ext == ".pdf":
        import fitz

        with fitz.open(stream=raw, filetype="pdf") as doc:
            if len(doc) > 50:
                raise ValueError("page limit")
            for i, p in enumerate(doc):
                text = p.get_text(sort=True)
                im = None
                if not text.strip() or p.get_images():
                    pix = p.get_pixmap(matrix=fitz.Matrix(1.4, 1.4), clip=fitz.Rect(0, 0, 1000, 1200))
                    im = decode(pix.tobytes("png"))
                yield i + 1, text, im
    elif ext == ".docx":
        import docx

        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            if sum(x.file_size for x in z.infolist()) > 32000000:
                raise ValueError("docx limit")
            images = [x for x in z.namelist() if x.startswith("word/media/")][:10]
            doc = docx.Document(io.BytesIO(raw))
            yield (
                1,
                "\n".join(
                    [p.text for p in doc.paragraphs]
                    + [" | ".join(c.text for c in r.cells) for t in doc.tables for r in t.rows]
                ),
                None,
            )
            for i, key in enumerate(images):
                yield i + 2, "", decode(z.read(key))
    elif ext in (".txt", ".md", ".csv", ".json", ".jsonl"):
        yield 1, raw.decode("utf-8-sig"), None
    else:
        raise ValueError("format")


def enqueue(
    engine,
    name,
    raw,
    model,
    visibility,
    version,
    expires,
    answer_mode="generative",
    access_group="",
    topic="",
    author="",
):
    if visibility == "public" and access_group:
        raise HTTPException(422, "公开资料不能绑定内部权限组")
    if answer_mode == "extractive":
        if not topic or Path(name).suffix.lower() not in (".md", ".txt"):
            raise HTTPException(422, "严格条款请按主题上传单份 UTF-8 Markdown 或 TXT 完整原文")
    elif topic or strict_topic(name):
        raise HTTPException(422, "政策资料请使用原文直出并指定主题")
    if Path(name).suffix.lower() not in {
        ".png",
        ".jpeg",
        ".webp",
        ".jpg",
        ".pdf",
        ".docx",
        ".md",
        ".csv",
        ".json",
        ".jsonl",
        ".txt",
    }:
        raise HTTPException(422, "不支持此文件格式")
    inspect_text(name)
    key = hashlib.sha256(
        json.dumps([name, model, visibility, version, expires, answer_mode, access_group, topic]).encode()
        + raw
    ).hexdigest()
    with engine.begin() as db:
        db.exec_driver_sql(
            """INSERT IGNORE INTO shop_docs(id,title,model,visibility,version,raw_file,updated,stage,expires,answer_mode,access_group,topic,author)
        VALUES(%s,%s,%s,%s,%s,%s,%s , 'pending',%s,%s,%s,%s,%s)""",
            (
                key,
                name,
                model,
                visibility,
                version,
                raw,
                time.time(),
                expires,
                answer_mode,
                access_group,
                topic,
                author,
            ),
        )
    return key


def work(engine):
    lease = str(uuid4())
    with engine.begin() as db:
        r = (
            db.exec_driver_sql(
                """SELECT * FROM shop_docs WHERE stage='pending' OR
            (stage='parsing' AND updated<%s) ORDER BY updated LIMIT 1 FOR UPDATE SKIP LOCKED""",
                (time.time() - 600,),
            )
            .mappings()
            .first()
        )
        if not r:
            return False
        db.exec_driver_sql(
            "UPDATE shop_docs SET lease=%s,updated=%s,stage='parsing' WHERE id=%s",
            (lease, time.time(), r["id"]),
        )
    chunks = []
    try:
        for n, text, im in pages(r["title"], r["raw_file"]):
            if im is not None:
                info = describe(im, r["visibility"] == "public" and os.getenv("DOCUMENT_VISION") == "1")
                text += "\n" + info["ocr"] + " " + info["observation"]
                im.thumbnail((480, 480))
            inspect_text(text)
            if r["answer_mode"] != "extractive" and re.search(
                r"隐私条款|隐私政策|退款标准|退款政策|退换货政策|保修政策", text
            ):
                raise ValueError("strict policy requires extractive mode")
            if r["answer_mode"] == "extractive":
                if not text.strip() or len(text) > 12000:
                    raise ValueError("invalid clause size")
                parts = [text]
            else:
                parts = KnowledgeBase._chunk_text(text.strip() or (r["title"] if im else ""))
            for i, part in enumerate(parts):
                chunks.append(
                    chunk(
                        r["title"],
                        r["model"],
                        r["version"],
                        r["visibility"],
                        part,
                        n,
                        r["expires"],
                        im if i == 0 else None,
                    )
                )
                chunks[-1].update(
                    answer_mode=r["answer_mode"], access_group=r["access_group"], topic=r["topic"]
                )
                if len(chunks) > 500:
                    raise ValueError("chunk limit")
        if not chunks or len(json.dumps(chunks)) > 14000000:
            raise ValueError("size")
        state, error = "review", ""
    except Exception as e:
        state, error, chunks = "failed", type(e).__name__, []
    with engine.begin() as db:
        db.exec_driver_sql(
            "UPDATE shop_docs SET chunks=%s,embedding=%s,stage=%s,error=%s,updated=%s,lease=NULL WHERE id=%s AND lease=%s",
            (
                json.dumps(chunks),
                json.dumps([c["visual"] for c in chunks if "visual" in c]),
                state,
                error,
                time.time(),
                r["id"],
                lease,
            ),
        )
    return True


def switch(engine, key, action, actor):
    with engine.begin() as db:
        row = (
            db.exec_driver_sql("SELECT * FROM shop_docs WHERE id=%s FOR UPDATE", (key,)).mappings().first()
        )
        if not row:
            raise HTTPException(404)
        from security.guards import can_read

        if (
            actor.directory._resolve(db, actor.session) != actor
            or actor.role != "admin"
            or not can_read(actor, row["visibility"], row["access_group"])
        ):
            raise HTTPException(403, "审核权限已变化")
        if action == "publish" and (row["answer_mode"] == "extractive" or row["access_group"]):
            if not row["author"] or actor.username == row["author"]:
                raise HTTPException(403, "敏感资料需由另一位有权限的管理员复核")
        state = row["stage"]
        if action == "retry" and state == "failed":
            target = "pending"
        elif action == "publish" and state in ("review", "archived"):
            db.exec_driver_sql(
                "UPDATE shop_docs SET stage='archived' WHERE title=%s AND model=%s AND visibility=%s AND access_group=%s AND answer_mode=%s AND topic=%s AND stage='published'",
                (
                    row["title"],
                    row["model"],
                    row["visibility"],
                    row["access_group"],
                    row["answer_mode"],
                    row["topic"],
                ),
            )
            target = "published"
        elif action == "archive" and state == "published":
            target = "archived"
        else:
            raise HTTPException(409, "当前版本状态不允许操作")
        db.exec_driver_sql(
            "UPDATE shop_docs SET stage=%s,updated=%s WHERE id=%s", (target, time.time(), key)
        )
        db.exec_driver_sql(
            "INSERT INTO doc_audit(doc_id,reviewer,action,created) VALUES(%s,%s,%s,%s)",
            (key, actor.username, action, time.time()),
        )
        db.exec_driver_sql("UPDATE shop_index_state SET revision=revision+1 WHERE id=1")
        return dict(stage=target)
