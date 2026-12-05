"""清退与出证的安全不变量测试。

python -m unittest drill_dispatch.tests.test_retention -v
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest

from drill_dispatch.credentials import (
    TIER_SELF_ONLY,
    CredentialError,
    Registrar,
    offline_verify,
)
from drill_dispatch.ed25519 import selftest as ed_selftest
from drill_dispatch.external import Cabinet, ReinspectStation
from drill_dispatch.registry import FactRegistry, RegistryError
from drill_dispatch.retention import PurgeOfficer
from drill_dispatch.router import Router
from drill_dispatch.runner import Runner
from drill_dispatch.verifier import PublicVerifier

ALLOWED = ["kind", "order_id", "item_id", "service", "receipt_id", "ts"]
DAY = "2026-12-05T00:00:00+00:00"
LATER = "2026-12-10T00:00:00+00:00"


def _bootstrap(root: str):
    """建柜、跑一笔 take+check+return，回事实登记处与查档柜。"""
    cab = Cabinet(root, "prod", "vault-main")
    ReinspectStation(root, "prod", "reinspect-1")
    cab.load_items({"ITEM-A": {"allowed_receiver": "GROUP-A"}})
    order = {
        "order_id": "WO-1", "item_id": "ITEM-A", "receiver": "GROUP-A",
        "cabinet": "vault-main", "station": "reinspect-1", "purpose": "领用",
    }
    Runner(root, os.path.join(root, "prod", "jobs"), "J1", order,
           "prod", Router(root)).run()
    Cabinet(root, "prod", "vault-main").give_back(
        {"idempotency_key": "rb", "intent_digest": "m",
         "ticket": {"order_id": "WO-1", "item_id": "ITEM-A",
                    "receiver": "GROUP-A"}})
    registry = FactRegistry(os.path.join(root, "archive"))
    officer = PurgeOfficer(registry, root)
    officer.ingest_service_receipts("prod", "vault-main")
    officer.ingest_service_receipts("prod", "reinspect-1")
    return registry, officer


class RetentionSafetyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        ed_selftest()  # RFC 8032 向量，整套测试只跑一次

    def setUp(self) -> None:
        self.root = tempfile.mkdtemp(prefix="dd-ret-")
        self.registry, self.officer = _bootstrap(self.root)
        self.take_fact = self.registry.facts_of_order("WO-1")[0]
        self.registrar = Registrar(os.path.join(self.root, "desk"),
                                   self.registry)
        self.registrar.enroll_subject("U1", "甲", ALLOWED)
        self.verifier = PublicVerifier(self.registrar)

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    # ---- 事实/附言分账 ----------------------------------------------
    def test_facts_never_contain_note_fields(self) -> None:
        self.registry.attach_note(
            self.take_fact["fact_id"], "机密调校参数 X9",
            expires_at=DAY, author="C")
        for f in self.registry.facts():
            self.assertEqual(
                set(f) - {"fact_id", "kind", "order_id", "item_id",
                          "receiver", "service", "receipt_id", "ts",
                          "fact_hash", "chain_hash"},
                set(),
            )
        self.assertEqual(self.registry.leak_audit(), [])

    def test_chain_tamper_is_detected(self) -> None:
        fid = self.take_fact["fact_id"]
        self.assertEqual(self.registry.verify_chain(), [])
        path = os.path.join(self.registry.root, "facts.jsonl")
        with open(path, encoding="utf-8") as f:
            lines = f.readlines()
        tampered = []
        for ln in lines:
            obj = json.loads(ln)
            if obj["fact_id"] == fid:
                obj["item_id"] = "ITEM-FORGE"
            tampered.append(json.dumps(obj, ensure_ascii=False,
                                       sort_keys=True, separators=(",", ":")))
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(tampered) + "\n")
        self.assertTrue(self.registry.verify_chain())

    # ---- 清退 --------------------------------------------------------
    def test_purge_deletes_due_keeps_live_and_immutes_facts(self) -> None:
        fid = self.take_fact["fact_id"]
        self.registry.attach_note(fid, "到期私料", expires_at=DAY, author="C")
        chain_before = [f["chain_hash"] for f in self.registry.facts()]
        result = self.officer.purge(DAY)
        self.assertEqual(result["purged_count"], 1)
        self.assertIsNone(self.registry.get_note(fid))
        self.assertFalse(os.path.exists(
            os.path.join(self.registry.notes_dir, f"{fid}.json")))
        # 事实链一字节不动
        self.assertEqual(
            chain_before, [f["chain_hash"] for f in self.registry.facts()])
        # 墓碑无原文
        tomb = self.registry.tombstones()[0]
        self.assertEqual(tomb["state"], "PURGED")
        self.assertNotIn("text", tomb)

    def test_purge_is_idempotent(self) -> None:
        fid = self.take_fact["fact_id"]
        self.registry.attach_note(fid, "到期私料", expires_at=DAY, author="C")
        first = self.officer.purge(DAY)
        second = self.officer.purge(DAY)
        self.assertEqual(first["purged_count"], 1)
        self.assertEqual(second["purged_count"], 0)
        self.assertEqual(len(self.registry.tombstones()), 1)

    def test_undue_note_survives_purge(self) -> None:
        fid = self.take_fact["fact_id"]
        self.registry.attach_note(fid, "长期备注", expires_at=LATER, author="C")
        self.officer.purge(DAY)
        self.assertIsNotNone(self.registry.get_note(fid))

    # ---- 出证字段闸门 ------------------------------------------------
    def test_credential_only_carries_allowed_fields(self) -> None:
        cred = self.registrar.issue_credential("U1", [self.take_fact["fact_id"]])
        disclosed = cred.env["payload"]["facts"][0]
        self.assertNotIn("receiver", disclosed)
        self.assertNotIn("purpose", disclosed)
        self.assertEqual(set(disclosed), set(ALLOWED))
        self.assertTrue(cred.verify_signature(self.registrar.public_key))

    def test_enroll_rejects_disallowed_field(self) -> None:
        # purpose 是回条里的附言性字段，从不在公开事实白名单内
        with self.assertRaises(CredentialError):
            self.registrar.enroll_subject("BAD", "越权", ["purpose"])

    def test_self_only_tier_blocks_public_issuance(self) -> None:
        self.registrar.set_access_tier("U1", TIER_SELF_ONLY)
        with self.assertRaises(CredentialError):
            self.registrar.issue_credential("U1", [self.take_fact["fact_id"]])

    # ---- 离线验签与防篡改 --------------------------------------------
    def test_offline_verify_detects_tamper(self) -> None:
        cred = self.registrar.issue_credential("U1", [self.take_fact["fact_id"]])
        env = cred.to_json()
        self.assertTrue(offline_verify(json.loads(json.dumps(env)))
                        ["signature_valid"])
        env["payload"]["facts"][0]["item_id"] = "ITEM-X"
        self.assertFalse(offline_verify(env)["signature_valid"])

    def test_public_docs_never_reference_purged_note(self) -> None:
        fid = self.take_fact["fact_id"]
        secret = "机密调校参数 X9"
        self.registry.attach_note(fid, secret, expires_at=DAY, author="C")
        cred = self.registrar.issue_credential("U1", [fid])
        self.officer.purge(DAY)
        scan = self.verifier.leak_scan()
        self.assertTrue(scan["clean"])
        # 凭据在清退后依旧可验，且内容里找不到私料
        view = self.verifier.verify(cred.id)
        self.assertTrue(view["signature_valid"])
        self.assertNotIn(secret, json.dumps(cred.to_json(), ensure_ascii=False))

    # ---- 撤销范围与勘误边界 ------------------------------------------
    def test_only_take_credential_can_be_revoked(self) -> None:
        check_fact = next(f for f in self.registry.facts() if f["kind"] == "check")
        check_cred = self.registrar.issue_credential(
            "U1", [check_fact["fact_id"]])
        with self.assertRaises(CredentialError):
            self.registrar.revoke_credential(check_cred.id, "误撤")
        take_cred = self.registrar.issue_credential(
            "U1", [self.take_fact["fact_id"]])
        self.registrar.revoke_credential(take_cred.id, "依请求撤销")
        self.assertEqual(self.verifier.verify(take_cred.id)["status"], "REVOKED")

    def test_revocation_keeps_fact_intact(self) -> None:
        cred = self.registrar.issue_credential(
            "U1", [self.take_fact["fact_id"]])
        before = self.registry.require(self.take_fact["fact_id"])["fact_hash"]
        self.registrar.revoke_credential(cred.id, "撤销")
        after = self.registry.require(self.take_fact["fact_id"])["fact_hash"]
        self.assertEqual(before, after)

    def test_correction_cannot_change_immutable_fields(self) -> None:
        cred = self.registrar.issue_credential(
            "U1", [self.take_fact["fact_id"]], scope_note="原描述")
        with self.assertRaises(CredentialError):
            self.registrar.issue_correction(
                "U1", cred.id, {"item_id": "ITEM-Z"}, "试图改件号")
        # 描述字段可以勘，且原证仍证明事实
        corr = self.registrar.issue_correction(
            "U1", cred.id, {"scope_note": "勘误后描述"}, "措辞订正")
        self.assertEqual(self.verifier.verify(cred.id)["status"], "SUPERSEDED")
        self.assertTrue(
            self.verifier.verify(corr.id)
            ["endorsement"]["original_still_proves_fact"])

    def test_correction_cannot_reinstate_revoked(self) -> None:
        cred = self.registrar.issue_credential(
            "U1", [self.take_fact["fact_id"]], scope_note="原描述")
        self.registrar.revoke_credential(cred.id, "撤销")
        corr = self.registrar.issue_correction(
            "U1", cred.id, {"scope_note": "勘误"}, "尝试翻案")
        self.assertFalse(
            self.verifier.verify(corr.id)
            ["endorsement"]["original_still_proves_fact"])

    # ---- 深核每天一轮 ------------------------------------------------
    def test_deep_verify_once_per_day_and_replay(self) -> None:
        cred = self.registrar.issue_credential(
            "U1", [self.take_fact["fact_id"]])
        a1 = self.registrar.deep_verify(cred, DAY)
        a2 = self.registrar.deep_verify(cred, DAY)
        self.assertEqual(a1.id, a2.id)
        a3 = self.registrar.deep_verify(cred, LATER)
        self.assertNotEqual(a1.id, a3.id)
        self.assertTrue(offline_verify(a1.to_json())["signature_valid"])

    def test_deep_verify_rejects_revoked(self) -> None:
        cred = self.registrar.issue_credential(
            "U1", [self.take_fact["fact_id"]])
        self.registrar.revoke_credential(cred.id, "撤销")
        with self.assertRaises(CredentialError):
            self.registrar.deep_verify(cred, DAY)

    # ---- 重复抽事实幂等 ----------------------------------------------
    def test_ingest_is_idempotent_on_replay(self) -> None:
        ids_once = [f["fact_id"] for f in self.registry.facts()]
        self.officer.ingest_service_receipts("prod", "vault-main")
        self.officer.ingest_service_receipts("prod", "reinspect-1")
        ids_twice = [f["fact_id"] for f in self.registry.facts()]
        self.assertEqual(ids_once, ids_twice)

    def test_ingest_rejects_broken_service_chain(self) -> None:
        ledger = os.path.join(self.root, "prod", "vault-main", "ledger.jsonl")
        with open(ledger, "a", encoding="utf-8") as f:
            f.write('{"seq": 99, "kind": "take"}\n')
        fresh_registry = FactRegistry(os.path.join(self.root, "archive2"))
        officer = PurgeOfficer(fresh_registry, self.root)
        with self.assertRaises(RegistryError):
            officer.ingest_service_receipts("prod", "vault-main")

    def test_git_worktree_lifecycle_and_readonly_cleanup(self) -> None:
        # 独立临时仓库：提交打 tag -> 只读工作树 -> 可被强制清理重建成新树
        from drill_dispatch.retention import GitArchive
        repo = os.path.join(self.root, "case_repo")
        wt_parent = os.path.join(self.root, "worktrees")
        os.makedirs(os.path.join(repo, "snap"))
        with open(os.path.join(repo, "snap", "f.txt"), "w") as f:
            f.write("清退前内容")
        ga = GitArchive(repo, wt_parent)
        ga.init()
        ga.commit_and_tag("pre", "快照", add_path=".")
        path = ga.add_readonly_worktree("pre", "old")
        self.assertTrue(os.path.exists(os.path.join(path, "snap", "f.txt")))
        self.assertFalse(os.access(os.path.join(path, "snap", "f.txt"), os.W_OK))
        # 强制清理只读树后，同名工作树可重新检出（重放不卡壳）
        ga.remove_worktree("old")
        self.assertFalse(os.path.exists(path))
        again = ga.add_readonly_worktree("pre", "old")
        self.assertTrue(os.path.exists(os.path.join(again, "snap", "f.txt")))


if __name__ == "__main__":
    unittest.main()
