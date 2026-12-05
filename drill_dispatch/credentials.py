"""查档柜与核验台：凭仍存在的档案发"只含许用内容"的公开证明。

三件套：
- Registrar     管请求人凭照（身份 + 可披露字段）、签发 Ed25519 密钥、
                  可离线重放的凭据信封，以及撤销/查阅等级/更正的状态账；
- Credential    自描述凭据：载荷只含白名单事实字段，附 Ed25519 签名；
                  持证人离柜后用公钥即可自行验真，无需连线核验台；
- Correction    勘误：只改"公开描述"，并显式声明原证明仍证明当时事实。

状态账 status.jsonl 同样是哈希链；凭据与状态只引用 fact_id，
绝不引用任何附言文件或其内容（清退后无悬空索引）。
"""
from __future__ import annotations

import base64
import os

from . import ed25519
from .codec import (
    append_jsonl,
    atomic_write,
    canonical,
    chained_hash,
    ensure_dir,
    now_ts,
    read_json,
    read_jsonl,
)
from .registry import FACT_FIELDS, FactRegistry

CREDENTIAL = "credential"
CORRECTION = "correction"
ATTESTATION = "deep-attestation"

# 证明里允许出现的字段 = 事实白名单去掉内部账字段，再加上证明自身元数据。
PUBLIC_FACT_FIELDS = tuple(f for f in FACT_FIELDS if f != "fact_id")

# 勘误可改的描述性字段（证明措辞层），与客观事实字段分开治理。
CORRECTABLE_DESCRIPTION_FIELDS = ("scope_note",)

# 勘误永远不得触碰的客观标识字段。
IMMUTABLE_FACT_FIELDS = (
    "order_id", "item_id", "receipt_id", "ts", "kind", "service",
)

ACTIVE = "ACTIVE"
REVOKED = "REVOKED"
SUPERSEDED = "SUPERSEDED"  # 被勘误覆盖描述，但原事实仍有效

# 查阅等级：PUBLIC 可公开出证；SELF_ONLY 仅本人可查，公开出口关闭。
TIER_PUBLIC = "PUBLIC"
TIER_SELF_ONLY = "SELF_ONLY"


class CredentialError(Exception):
    """出证被拒：身份/披露字段/档案/查阅等级不满足。"""


def b64e(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def b64d(txt: str) -> bytes:
    return base64.b64decode(txt.encode("ascii"))


class Credential:
    """可序列化、可离线验签的凭据信封。"""

    def __init__(self, envelope: dict):
        self.env = envelope

    @property
    def id(self) -> str:
        return self.env["payload"]["credential_id"]

    def to_json(self) -> dict:
        return self.env

    @staticmethod
    def sign_message(payload: dict) -> bytes:
        """签名覆盖规范化载荷；验签时用同一函数复算。"""
        return canonical(payload).encode("utf-8")

    def verify_signature(self, public_key: bytes) -> bool:
        payload = self.env["payload"]
        sig = b64d(self.env["signature"])
        return ed25519.verify(public_key, self.sign_message(payload), sig)


class Registrar:
    """查档柜 + 核验台（本地目录模拟，密钥不出柜）。"""

    def __init__(self, root: str, registry: FactRegistry):
        self.root = ensure_dir(root)
        self.registry = registry
        self.key_path = os.path.join(root, "issuer_key.json")
        self.subjects_path = os.path.join(root, "subjects.json")
        self.status_path = os.path.join(root, "status.jsonl")
        self.cred_dir = ensure_dir(os.path.join(root, "credentials"))
        self.attest_dir = ensure_dir(os.path.join(root, "attestations"))
        self._load_or_create_key()
        self.subjects = (
            read_json(self.subjects_path)
            if os.path.exists(self.subjects_path)
            else {}
        )

    # ---- 密钥（私钥只落柜内，公开侧只分发公钥） ---------------------
    def _load_or_create_key(self) -> None:
        if os.path.exists(self.key_path):
            blob = read_json(self.key_path)
            self.private_key = b64d(blob["private_seed_b64"])
            self.public_key = b64d(blob["public_key_b64"])
        else:
            seed, pub = ed25519.generate_keypair()
            self.private_key, self.public_key = seed, pub
            atomic_write(
                self.key_path,
                {
                    "alg": "Ed25519(RFC8032)",
                    "private_seed_b64": b64e(seed),
                    "public_key_b64": b64e(pub),
                    "created_at": now_ts(),
                },
            )

    def public_did(self) -> dict:
        """公开验签材料：任何人据此离线验凭据，不暴露私钥。"""
        return {
            "issuer": "drill-archive-desk",
            "alg": "Ed25519",
            "public_key_b64": b64e(self.public_key),
        }

    # ---- 请求人凭照与可披露字段 -------------------------------------
    def enroll_subject(self, subject_id: str, display_name: str,
                       allowed_fields: list[str]) -> dict:
        for f in allowed_fields:
            if f not in PUBLIC_FACT_FIELDS:
                raise CredentialError(f"字段 {f} 不在案件许用披露清单内")
        self.subjects[subject_id] = {
            "subject_id": subject_id,
            "display_name": display_name,
            "allowed_fields": list(allowed_fields),
            "access_tier": TIER_PUBLIC,
            "enrolled_at": now_ts(),
        }
        atomic_write(self.subjects_path, self.subjects)
        return self.subjects[subject_id]

    def _subject(self, subject_id: str) -> dict:
        s = self.subjects.get(subject_id)
        if s is None:
            raise CredentialError(f"请求人 {subject_id} 无凭照（未登记）")
        return s

    def set_access_tier(self, subject_id: str, tier: str) -> dict:
        if tier not in (TIER_PUBLIC, TIER_SELF_ONLY):
            raise CredentialError(f"未知查阅等级 {tier}")
        s = self._subject(subject_id)
        s["access_tier"] = tier
        s["tier_changed_at"] = now_ts()
        atomic_write(self.subjects_path, self.subjects)
        return s

    # ---- 状态账（哈希链） -------------------------------------------
    def _last_status_hash(self) -> str:
        entries = read_jsonl(self.status_path)
        return entries[-1]["chain_hash"] if entries else ""

    def _record_status(self, entry: dict) -> dict:
        entry = dict(entry)
        entry["ts"] = now_ts()
        entry["chain_hash"] = chained_hash(
            self._last_status_hash(),
            {k: v for k, v in entry.items() if k != "chain_hash"},
        )
        append_jsonl(self.status_path, entry)
        return entry

    def status_of(self, credential_id: str) -> dict | None:
        latest = None
        for e in read_jsonl(self.status_path):
            if e.get("credential_id") == credential_id:
                latest = e
        return latest

    def verify_status_chain(self) -> list[str]:
        problems = []
        prev = ""
        for i, e in enumerate(read_jsonl(self.status_path)):
            link_body = {k: v for k, v in e.items() if k != "chain_hash"}
            expect = chained_hash(prev, link_body)
            if e["chain_hash"] != expect:
                problems.append(f"状态账第 {i + 1} 条链哈希断裂")
            prev = e["chain_hash"]
        return problems

    # ---- 出证 -------------------------------------------------------
    def _project(self, fact: dict, subject: dict) -> dict:
        """按请求人许用字段投影：只留白名单内字段，其余一律不外发。"""
        projected = {}
        for f in PUBLIC_FACT_FIELDS:
            if f in subject["allowed_fields"] and f in fact:
                projected[f] = fact[f]
        return projected

    def issue_credential(self, subject_id: str, fact_ids: list[str],
                         scope_note: str = "") -> Credential:
        """发一张只含许用内容、只引用现存事实的证明。"""
        subject = self._subject(subject_id)
        if subject["access_tier"] != TIER_PUBLIC:
            raise CredentialError(
                f"请求人 {subject_id} 当前查阅等级为 {subject['access_tier']}，"
                "公开出证出口关闭"
            )
        facts = [self.registry.require(fid) for fid in fact_ids]
        disclosed = [self._project(f, subject) for f in facts]

        seq = len([e for e in read_jsonl(self.status_path)
                   if e.get("entry_type") == CREDENTIAL]) + 1
        credential_id = f"CRED-{seq:06d}"
        payload = {
            "credential_id": credential_id,
            "issuer": "drill-archive-desk",
            "subject_id": subject_id,
            "issued_at": now_ts(),
            "scope_note": scope_note,
            # 只挂事实号；任何附言文件路径/内容都不出现在这里
            "fact_refs": list(fact_ids),
            "facts": disclosed,
            "fact_hashes": [f["fact_hash"] for f in facts],
        }
        envelope = {
            "issuer_did": self.public_did(),
            "payload": payload,
            "signature": b64e(
                ed25519.sign(self.private_key,
                             Credential.sign_message(payload))
            ),
        }
        atomic_write(os.path.join(self.cred_dir, f"{credential_id}.json"), envelope)
        self._record_status(
            {
                "entry_type": CREDENTIAL,
                "credential_id": credential_id,
                "subject_id": subject_id,
                "fact_refs": list(fact_ids),
                "state": ACTIVE,
            }
        )
        return Credential(envelope)

    def load_credential(self, credential_id: str) -> Credential:
        path = os.path.join(self.cred_dir, f"{credential_id}.json")
        if not os.path.exists(path):
            raise CredentialError(f"凭据 {credential_id} 不存在")
        return Credential(read_json(path))

    def load_document(self, doc_id: str) -> Credential:
        """按编号加载凭据或深核证（两个目录都找）。"""
        for base in (self.cred_dir, self.attest_dir):
            path = os.path.join(base, f"{doc_id}.json")
            if os.path.exists(path):
                return Credential(read_json(path))
        raise CredentialError(f"编号 {doc_id} 查无凭据")

    # ---- 撤销：只撤本次实际领出 -------------------------------------
    def revoke_credential(self, credential_id: str, reason: str) -> dict:
        cred = self.load_credential(credential_id)
        # 只允许撤销"实际领出"类证明，复检/归还证明不在撤销范围
        kinds = {f["kind"] for f in cred.env["payload"]["facts"]}
        if kinds != {"take"}:
            raise CredentialError(
                f"撤销仅针对实际领出（take）证明；本证明事实类型 {sorted(kinds)}"
            )
        return self._record_status(
            {
                "entry_type": "revocation",
                "credential_id": credential_id,
                "state": REVOKED,
                "reason": reason,
            }
        )

    # ---- 勘误：改公开描述，不动事实 ---------------------------------
    def issue_correction(self, subject_id: str, original_credential_id: str,
                         corrected_fields: dict, justification: str) -> Credential:
        """对已发证明的公开描述出勘误；原证明仍证明当时事实。"""
        original = self.load_credential(original_credential_id)
        subject = self._subject(subject_id)
        # 勘误字段分两类：事实字段须在请求人许用清单内；描述字段走单独清单
        for f in corrected_fields:
            if f in CORRECTABLE_DESCRIPTION_FIELDS:
                continue
            if f not in subject["allowed_fields"]:
                raise CredentialError(f"勘误字段 {f} 超出请求人许用清单")
        # 勘误不得触碰客观标识（单号/件号/回条号/时间/类型/服务），只能改描述
        bad = set(IMMUTABLE_FACT_FIELDS) & set(corrected_fields)
        unknown = set(corrected_fields) - set(
            CORRECTABLE_DESCRIPTION_FIELDS) - set(PUBLIC_FACT_FIELDS)
        if unknown:
            raise CredentialError(f"未知勘误字段 {sorted(unknown)}")
        if bad:
            raise CredentialError(f"勘误不得修改客观标识字段 {sorted(bad)}")

        seq = len([e for e in read_jsonl(self.status_path)
                   if e.get("entry_type") == CORRECTION]) + 1
        correction_id = f"CORR-{seq:06d}"
        # 原证若已撤销，勘误不能让其重新背书：事实虽未改，但不再具备见证资格
        original_status = self.status_of(original_credential_id)
        original_revoked = bool(
            original_status and original_status["state"] == REVOKED)
        payload = {
            "credential_id": correction_id,
            "issuer": "drill-archive-desk",
            "subject_id": subject_id,
            "issued_at": now_ts(),
            "correction_type": CORRECTION,
            "original_credential_id": original_credential_id,
            "original_fact_refs": list(original.env["payload"]["fact_refs"]),
            "original_fact_hashes": list(original.env["payload"]["fact_hashes"]),
            "corrected_fields": corrected_fields,
            "justification": justification,
            # 事实哈希本身不变；但原证若已撤销，勘误明确承认其不再为事实背书
            "facts_unchanged": True,
            "original_revoked": original_revoked,
        }
        envelope = {
            "issuer_did": self.public_did(),
            "payload": payload,
            "signature": b64e(
                ed25519.sign(self.private_key,
                             Credential.sign_message(payload))
            ),
        }
        atomic_write(os.path.join(self.cred_dir, f"{correction_id}.json"), envelope)
        self._record_status(
            {
                "entry_type": CORRECTION,
                "credential_id": correction_id,
                "original_credential_id": original_credential_id,
                "state": ACTIVE,
            }
        )
        # 原证明描述被覆盖，但状态不是撤销：标记 SUPERSEDED 且事实仍有效
        self._record_status(
            {
                "entry_type": "supersede",
                "credential_id": original_credential_id,
                "correction_id": correction_id,
                "state": SUPERSEDED,
                "facts_unchanged": True,
            }
        )
        return Credential(envelope)

    # ---- 当日深核：每天一轮，出可离线重放的核验证 -------------------
    def deep_verify(self, credential: Credential, day: str) -> Credential:
        """当天唯一一轮深核：回账链逐条复核事实，再签发深核证。"""
        payload = credential.env["payload"]
        # 深核 = 每条事实都还在账上、哈希未变、账链完整，且未被撤销
        for fid, fhash in zip(payload["fact_refs"], payload["fact_hashes"]):
            fact = self.registry.require(fid)
            if fact["fact_hash"] != fhash:
                raise CredentialError(f"深核失败：{fid} 事实哈希与出证时不一致")
        if self.registry.verify_chain():
            raise CredentialError("深核失败：事实账哈希链不完整")
        st = self.status_of(credential.id)
        if st and st["state"] == REVOKED:
            raise CredentialError("深核失败：凭据已撤销")

        # 每天每证至多一轮：命中同日深核直接回原证，不重复签发
        for e in read_jsonl(self.status_path):
            if (e.get("entry_type") == ATTESTATION
                    and e.get("credential_id") == credential.id
                    and e.get("day") == day):
                return self.load_document(e["attestation_id"])

        seq = len([e for e in read_jsonl(self.status_path)
                   if e.get("entry_type") == ATTESTATION]) + 1
        attestation_id = f"ATT-{seq:06d}"
        att_payload = {
            "credential_id": attestation_id,
            "issuer": "drill-archive-desk",
            "attestation_type": ATTESTATION,
            "day": day,
            "target_credential_id": credential.id,
            "verified_fact_refs": list(payload["fact_refs"]),
            "verified_fact_hashes": list(payload["fact_hashes"]),
            "registry_chain_tip": self.registry._last_hash(),
            "issued_at": now_ts(),
        }
        envelope = {
            "issuer_did": self.public_did(),
            "payload": att_payload,
            "signature": b64e(
                ed25519.sign(self.private_key,
                             Credential.sign_message(att_payload))
            ),
        }
        atomic_write(os.path.join(self.attest_dir, f"{attestation_id}.json"),
                     envelope)
        self._record_status(
            {
                "entry_type": ATTESTATION,
                "attestation_id": attestation_id,
                "credential_id": credential.id,
                "day": day,
                "state": ACTIVE,
            }
        )
        return Credential(envelope)

    def load_attestation(self, attestation_id: str) -> Credential:
        path = os.path.join(self.attest_dir, f"{attestation_id}.json")
        if not os.path.exists(path):
            raise CredentialError(f"深核证 {attestation_id} 不存在")
        return Credential(read_json(path))


def offline_verify(envelope: dict) -> dict:
    """离柜核验：只凭公钥与信封本身，不访问查档柜任何目录。"""
    did = envelope["issuer_did"]
    cred = Credential(envelope)
    sig_ok = cred.verify_signature(b64d(did["public_key_b64"]))
    return {
        "credential_id": envelope["payload"]["credential_id"],
        "signature_valid": sig_ok,
        "subject_id": envelope["payload"].get("subject_id"),
        "fact_refs": envelope["payload"].get("fact_refs")
        or envelope["payload"].get("verified_fact_refs"),
    }
