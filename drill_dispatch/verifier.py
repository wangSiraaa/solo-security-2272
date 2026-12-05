"""公开核验台：清退后任何人可独立核对的查询与验真入口。

回答四件事：
1. 凭据本身签名是否真（离线可验，只靠信封内公钥）；
2. 凭据当前状态（有效 / 已撤销 / 描述被勘误覆盖）；
3. 旧证与勘误如何共存——谁能替谁背书、谁不能替代谁；
4. 公开结果里是否还能找到任何到期附言（必须找不到）。
"""
from __future__ import annotations

import os

from .codec import canonical, read_json, read_jsonl
from .credentials import (
    ACTIVE,
    ATTESTATION,
    CORRECTION,
    CREDENTIAL,
    REVOKED,
    Registrar,
    offline_verify,
)
from .registry import PURGED


class PublicVerifier:
    def __init__(self, registrar: Registrar):
        self.registrar = registrar
        self.registry = registrar.registry

    # ---- 基础验真 ---------------------------------------------------
    def _open_envelope(self, doc_id: str) -> dict:
        for sub in ("credentials", "attestations"):
            path = os.path.join(self.registrar.root, sub, f"{doc_id}.json")
            if os.path.exists(path):
                return read_json(path)
        raise VerificationError(f"编号 {doc_id} 查无凭据")

    def verify(self, doc_id: str) -> dict:
        """按编号验一张凭据/勘误/深核证，返回完整核验结论。"""
        envelope = self._open_envelope(doc_id)
        base = offline_verify(envelope)
        payload = envelope["payload"]
        ptype = payload.get("correction_type") or payload.get(
            "attestation_type") or CREDENTIAL

        result = {
            "doc_id": doc_id,
            "doc_type": ptype,
            "signature_valid": base["signature_valid"],
            "status": self._status_text(doc_id),
        }

        if ptype == CREDENTIAL:
            result["fact_scope"] = self._fact_scope(payload)
            result["endorsement"] = self._endorsement(doc_id)
        elif ptype == CORRECTION:
            result["correction"] = {
                "original_credential_id": payload["original_credential_id"],
                "corrected_fields": payload["corrected_fields"],
                "facts_unchanged": payload["facts_unchanged"],
            }
            result["endorsement"] = self._correction_endorsement(doc_id, payload)
        elif ptype == ATTESTATION:
            result["attestation"] = {
                "day": payload["day"],
                "target": payload["target_credential_id"],
                "registry_chain_tip": payload["registry_chain_tip"],
            }
        return result

    def _status_text(self, doc_id: str) -> str:
        latest = self.registrar.status_of(doc_id)
        return latest["state"] if latest else ACTIVE

    def _fact_scope(self, payload: dict) -> dict:
        """查证明的事实范围：逐条回账，确认事实仍在且哈希未变。"""
        scope = []
        for fid, fhash in zip(payload["fact_refs"], payload["fact_hashes"]):
            fact = self.registry.get(fid)
            scope.append(
                {
                    "fact_id": fid,
                    "still_in_registry": fact is not None,
                    "hash_unchanged": bool(fact and fact["fact_hash"] == fhash),
                    "kind": fact["kind"] if fact else None,
                    "order_id": fact["order_id"] if fact else None,
                    "item_id": fact["item_id"] if fact else None,
                }
            )
        return {"facts": scope}

    # ---- 旧证 vs 勘误：谁替谁背书 ----------------------------------
    def _endorsement(self, credential_id: str) -> dict:
        """一张普通证明当前能为什么背书。"""
        status = self._status_text(credential_id)
        corrections = self._corrections_of(credential_id)
        return {
            "rule": "原证明背书当时事实；勘误只覆盖公开描述，不替代事实见证",
            "credential_state": status,
            "valid_for_historical_fact": status != REVOKED,
            "covered_by_corrections": corrections,
            "description_authoritative_doc": (
                corrections[-1] if corrections else credential_id
            ),
        }

    def _corrections_of(self, original_id: str) -> list[str]:
        out = []
        for e in read_jsonl(self.registrar.status_path):
            if e.get("entry_type") == "supersede" \
                    and e.get("credential_id") == original_id:
                out.append(e["correction_id"])
        return out

    def _correction_endorsement(self, corr_id: str, payload: dict) -> dict:
        original_id = payload["original_credential_id"]
        original_status = self._status_text(original_id)
        # 原证撤销（无论撤销发生在勘误前还是勘误后）都使其失去事实背书资格
        original_revoked = original_status == REVOKED or payload.get(
            "original_revoked", False)
        return {
            "rule": "勘误为描述性内容背书；它引用原事实哈希，不能替原证证明事实",
            "original_credential_id": original_id,
            "original_still_proves_fact":
                not original_revoked and payload["facts_unchanged"],
            "original_state": original_status,
            # 勘误不能给被撤销的原证"翻案"
            "can_reinstate_revoked": False,
        }

    # ---- 防泄漏：公开结果里找不到到期附言 ---------------------------
    def leak_scan(self) -> dict:
        """扫描全部公开凭据文件与可查询结果，确认无任何附言残留/索引。"""
        leaks = []
        # 现存附言原文（清退前也不应出现在公开凭据里）
        live_notes = [
            read_json(os.path.join(self.registry.notes_dir, n))
            for n in os.listdir(self.registry.notes_dir)
            if n.endswith(".json")
        ]
        # 已删附言的旧哈希与 note_id 也不许被公开文件引用
        tombs = self.registry.tombstones()
        forbidden_strings = [n["text"] for n in live_notes if n.get("text")]
        forbidden_ids = [t["note_id"] for t in tombs]
        forbidden_hashes = [t["former_sha256"] for t in tombs]

        for sub in ("credentials", "attestations"):
            base = os.path.join(self.registrar.root, sub)
            if not os.path.isdir(base):
                continue
            for name in sorted(os.listdir(base)):
                if not name.endswith(".json"):
                    continue
                blob = canonical(read_json(os.path.join(base, name)))
                for s in forbidden_strings:
                    if s in blob:
                        leaks.append(f"{sub}/{name} 内含附言原文")
                for nid in forbidden_ids:
                    if nid in blob:
                        leaks.append(f"{sub}/{name} 仍索引已删附言 {nid}")
                for h in forbidden_hashes:
                    if h in blob:
                        leaks.append(f"{sub}/{name} 仍引用已删附言哈希")
        # 状态账同样不许指回已删内容
        status_blob = canonical(read_jsonl(self.registrar.status_path))
        for nid in forbidden_ids:
            if nid in status_blob:
                leaks.append(f"状态账仍索引已删附言 {nid}")
        return {
            "purged_note_count": len(tombs),
            "tombstone_states": sorted({t["state"] for t in tombs}) or [],
            "all_tombstones_are_purged":
                all(t["state"] == PURGED for t in tombs),
            "leaks": leaks,
            "clean": not leaks,
        }
