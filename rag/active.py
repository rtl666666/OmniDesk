from fastapi import HTTPException

from rag.policies import PolicyGraph, Snapshot


def lookup(actor, question, group=None):
    """None means no managed topic. An ambiguous managed topic must never fall through."""
    from security.guards import public_only

    allowed = {"public"} if public_only.get() else {"public", *actor.groups}
    if group:
        if actor.role != "admin" and group not in allowed:
            raise HTTPException(403, "无权访问该组")
        allowed = {group}
    with actor.directory.connect() as db:
        rows = db.exec_driver_sql(
            """SELECT h.scope,h.active_id,h.generation,r.body FROM qa_heads h
            JOIN qa_releases r ON r.id=h.active_id WHERE h.scope IN ("""
            + ",".join(["%s"] * len(allowed))
            + ")",
            tuple(allowed),
        ).all()
    found = []
    for scope, rid, generation, raw in rows:
        graph = PolicyGraph(Snapshot.model_validate_json(raw))
        if not any(c.topic in question for c in graph.by_id.values()):
            continue
        rule, state = graph.resolve(question)
        found.append(dict(group=scope, version=rid, generation=generation, decision=state, rule=rule))
    if not found:
        return None
    actor.check()
    specific = [f for f in found if f["group"] != "public"]
    selected = specific or found
    return selected[0] if len(selected) == 1 else dict(decision="clarify", rule=None)
