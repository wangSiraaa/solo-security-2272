"""事实登记处（账链）：把"领物事实"与"私人附言"分账登记。

核心切分（题眼：拆清事实和记录内的附言）：
- facts.jsonl    只放可出证的最小事实，哈希链防篡改，永不因清退而改动；
- notes/         每条私人附言单独成文件，按 fact_id 挂靠，带独立到期日；
                 清退就是物理删除 note 文件并写墓碑，facts.jsonl 一个字节都不碰。

事实从现有保管柜/复检站的真实回条抽取（external.Service 的台账），
因此"账链验成一条领物事实"= 取件回条 + 复检回条 + 归还回条在各自哈希链上
均可验，且同单同件、时间先后成立。
"""
from __future__ import annotations

import os
from dataclasses import dataclass

from .codec import (
    append_jsonl,
    atomic_write,
    canonical,
    chained_hash,
    digest,
    ensure_dir,
    now_ts,
    read_json,
    read_jsonl,
    sha256_file,
)

# 事实动作类型（只含可出证的客观动作，没有任何附言字段）
TAKE = "take"
RETURN = "return"
CHECK = "check"
FACT_KINDS = (TAKE, RETURN, CHECK)

# 清退后的墓碑标记；墓碑不含原文，只留"这里曾有一条附言"的审计痕迹
PURGED = "PURGED"


class RegistryError(Exception):
    """登记处拒绝（事实不成立、字段越权、附言不存在等）。"""


@dataclass
class Fact:
    data: dict

    @property
    def fact_id(self) -> str:
        return self.data["fact_id"]

    @property
    def kind(self) -> str:
        return self.data["kind"]


# 事实允许落账的白名单字段——白名单之外一律不进事实账，从源头杜绝附言混入。
FACT_FIELDS = (
    "fact_id",
    "kind",
    "order_id",
    "item_id",
    "receiver",
    "service",
    "receipt_id",
    "ts",
)


class FactRegistry:
    def __init__(self, root: str):
        self.root = ensure_dir(root)
        self.facts_path = os.path.join(root, "facts.jsonl")
        self.notes_dir = ensure_dir(os.path.join(root, "notes"))
        self.tombstones_path = os.path.join(root, "tombstones.jsonl")
        self.state_path = os.path.join(root, "registry_state.json")
        self.state = (
            read_json(self.state_path)
            if os.path.exists(self.state_path)
            else {"seq": 0, "created_at": now_ts(), "purged_at": None}
        )

    def _persist_state(self) -> None:
        atomic_write(self.state_path, self.state)

    # ---- 落账 -------------------------------------------------------
    def register_fact(self, kind: str, source_receipt: dict) -> Fact:
        """从一张真实回条抽取最小事实落账；重复回条幂等返回原事实。"""
        if kind not in FACT_KINDS:
            raise RegistryError(f"未知事实类型 {kind}")
        receipt_id = source_receipt["receipt_id"]
        existing = self.find_by_receipt(receipt_id)
        if existing is not None:
            return existing

        # 白名单抽取：回条里的 purpose 等附言性质字段不会进入事实。
        record = {
            "kind": kind,
            "order_id": source_receipt["order_id"],
            "item_id": source_receipt["item_id"],
            "service": source_receipt["service"],
            "receipt_id": receipt_id,
            "ts": source_receipt["ts"],
        }
        if kind in (TAKE, RETURN):
            record["receiver"] = source_receipt["receiver"]
        else:  # 复检回条没有 receiver，显式留空，不臆造
            record["receiver"] = None

        self.state["seq"] += 1
        record = {k: record[k] for k in FACT_FIELDS if k in record}
        record["fact_id"] = f"FACT-{self.state['seq']:06d}"
        record = {k: record[k] for k in FACT_FIELDS}
        record["fact_hash"] = digest(record)
        prev = self._last_hash()
        record["chain_hash"] = chained_hash(prev, record)
        append_jsonl(self.facts_path, record)
        self._persist_state()
        return Fact(record)

    def _last_hash(self) -> str:
        facts = read_jsonl(self.facts_path)
        return facts[-1]["chain_hash"] if facts else ""

    # ---- 查询 -------------------------------------------------------
    def facts(self) -> list[dict]:
        return read_jsonl(self.facts_path)

    def get(self, fact_id: str) -> dict | None:
        for f in self.facts():
            if f["fact_id"] == fact_id:
                return f
        return None

    def require(self, fact_id: str) -> dict:
        fact = self.get(fact_id)
        if fact is None:
            raise RegistryError(f"事实 {fact_id} 不存在")
        return fact

    def find_by_receipt(self, receipt_id: str) -> Fact | None:
        for f in self.facts():
            if f["receipt_id"] == receipt_id:
                return Fact(f)
        return None

    def facts_of_order(self, order_id: str) -> list[dict]:
        return [f for f in self.facts() if f["order_id"] == order_id]

    # ---- 私人附言（与事实分账） -------------------------------------
    def attach_note(self, fact_id: str, note_text: str,
                    expires_at: str, author: str) -> dict:
        """给事实挂一条私人附言；附言独立成文件，绝不进 facts.jsonl。"""
        self.require(fact_id)
        note_path = self._note_path(fact_id)
        if os.path.exists(note_path):
            raise RegistryError(f"{fact_id} 已挂附言，须先清退再重挂")
        note = {
            "note_id": f"NOTE-{fact_id}",
            "fact_id": fact_id,
            "author": author,
            "text": note_text,
            "expires_at": expires_at,
            "attached_at": now_ts(),
        }
        atomic_write(note_path, note)
        return note

    def get_note(self, fact_id: str) -> dict | None:
        path = self._note_path(fact_id)
        if not os.path.exists(path):
            return None
        return read_json(path)

    def _note_path(self, fact_id: str) -> str:
        return os.path.join(self.notes_dir, f"{fact_id}.json")

    def due_notes(self, as_of: str) -> list[str]:
        """返回到期（expires_at <= as_of）且仍在柜的附言所挂事实号。"""
        due = []
        for name in sorted(os.listdir(self.notes_dir)):
            if not name.endswith(".json"):
                continue
            note = read_json(os.path.join(self.notes_dir, name))
            if note["expires_at"] <= as_of:
                due.append(note["fact_id"])
        return due

    # ---- 清退 -------------------------------------------------------
    def purge_due_notes(self, as_of: str) -> dict:
        """物理删除到期附言，写墓碑；事实账只读不动。

        墓碑只记录 note_id / fact_id / 删除时间与被删文件的旧哈希，
        不含附言原文——公开侧拿到墓碑也无法还原私料。
        """
        purged = []
        for fact_id in self.due_notes(as_of):
            path = self._note_path(fact_id)
            old_hash = sha256_file(path)
            os.unlink(path)  # 真删，不是标记隐藏
            tomb = {
                "note_id": f"NOTE-{fact_id}",
                "fact_id": fact_id,
                "purged_at": now_ts(),
                "as_of": as_of,
                "former_sha256": old_hash,
                "state": PURGED,
            }
            append_jsonl(self.tombstones_path, tomb)
            purged.append(tomb)
        if purged:
            self.state["purged_at"] = now_ts()
            self._persist_state()
        return {"purged_count": len(purged), "purged": purged}

    def tombstones(self) -> list[dict]:
        return read_jsonl(self.tombstones_path)

    # ---- 验链与防泄漏 -----------------------------------------------
    def verify_chain(self) -> list[str]:
        """重算事实哈希链，返回断链说明；空列表即账完整。"""
        problems = []
        prev = ""
        for i, f in enumerate(self.facts()):
            body = {k: f[k] for k in FACT_FIELDS}
            if digest(body) != f["fact_hash"]:
                problems.append(f"事实 {f.get('fact_id')} 内容哈希不符（被改写）")
            # chained_hash 内部会剔除 hash 字段；这里再显式剥掉链元数据，
            # 保证参与哈希的只有事实体 + 内容哈希。
            link_body = {k: v for k, v in f.items()
                         if k not in ("chain_hash",)}
            expect = chained_hash(prev, link_body)
            if f["chain_hash"] != expect:
                problems.append(f"事实账第 {i + 1} 条链哈希断裂")
            prev = f["chain_hash"]
        return problems

    def leak_audit(self) -> list[str]:
        """检查事实账里是否混入任何附言/私料字段或已知附言文本。"""
        problems = []
        allowed = set(FACT_FIELDS) | {"fact_hash", "chain_hash"}
        note_texts = [
            read_json(os.path.join(self.notes_dir, n))["text"]
            for n in os.listdir(self.notes_dir)
            if n.endswith(".json")
        ]
        for f in self.facts():
            extra = set(f) - allowed
            if extra:
                problems.append(f"{f['fact_id']} 出现非许用字段 {sorted(extra)}")
            blob = canonical(f)
            for text in note_texts:
                if text and text in blob:
                    problems.append(f"{f['fact_id']} 内联了附言原文")
        return problems
