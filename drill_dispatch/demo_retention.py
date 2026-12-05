#!/usr/bin/env python3
"""清退与出证端到端演练（可重放，零第三方依赖）。

叙事对照（隐喻 -> 本系统实体）见 README「清退演练」一节。阶段：
  S1 建柜跑真实领物：取件 -> 复检 -> 归还，回条全部上哈希链
  S2 抽事实成班次档案；私人附言与事实分账，附言带到期日
  S3 Git 留清退前旧版工作树（tag + 只读 worktree）
  S4 查档柜登记请求人凭照与许用字段，发只含许用内容的公开证明
  S5 清退日：到期附言真删除、立墓碑；事实账不动、公开件无悬空索引
  S6 离柜离线重放旧证（纯公钥验签），旧证编号仍可查
  S7 勘误：乙提交合规勘误，原证明仍证明当时事实；辨别有效旧证与已核更正
  S8 只撤本次实际领出；查证明事实范围；降本人查阅等级后不再外发原凭据
  S9 当天一轮深核：离柜后持证人自行重放，柜内私料已删
  S10 普通合规结案仍能出证；公开结果里找不到任何到期备注
"""
from __future__ import annotations

import json
import os
import shutil
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from drill_dispatch.codec import read_json
from drill_dispatch.credentials import (
    TIER_PUBLIC,
    TIER_SELF_ONLY,
    CredentialError,
    Registrar,
    offline_verify,
)
from drill_dispatch.ed25519 import selftest as ed_selftest
from drill_dispatch.external import Cabinet, ReinspectStation
from drill_dispatch.registry import FactRegistry
from drill_dispatch.retention import GitArchive, PurgeOfficer
from drill_dispatch.router import Router
from drill_dispatch.runner import Runner
from drill_dispatch.verifier import PublicVerifier

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "runtime_retention")
# 演示用的 Git 仓库就建在 runtime 内，随 runtime 整体重建/删除，
# 绝不污染外层工程仓库；旧版工作树检出到其同级的独立目录。
DEMO_REPO = os.path.join(ROOT, "case_repo")
WORKTREE_PARENT = os.path.join(ROOT, "worktrees")

# 固定时钟：清退日 = 2026-12-05（与任务当天一致），到期判断可重放
DAY_EARLY = "2026-11-20T00:00:00+00:00"
CLEANUP_DAY = "2026-12-05T00:00:00+00:00"
DAY_AFTER = "2026-12-06T00:00:00+00:00"

STEP = 0


def h1(title: str) -> None:
    print("\n" + "=" * 74)
    print(title)
    print("=" * 74)


def check(cond: bool, msg: str) -> None:
    global STEP
    STEP += 1
    mark = "PASS" if cond else "FAIL"
    print(f"[{mark}] {STEP:02d} {msg}")
    if not cond:
        raise AssertionError(msg)


def order(order_id: str, item_id: str, receiver: str, purpose: str) -> dict:
    return {
        "order_id": order_id,
        "item_id": item_id,
        "receiver": receiver,
        "cabinet": "vault-main",
        "station": "reinspect-1",
        "purpose": purpose,
    }


def _force_rmtree(path: str) -> None:
    """删除含只读文件（旧版工作树）的目录：失败时恢复写位后重试。"""
    def _on_error(func, target, _exc):
        os.chmod(os.path.dirname(target), 0o755)
        os.chmod(target, 0o755 if os.path.isdir(target) else 0o644)
        func(target)

    shutil.rmtree(path, onerror=_on_error)


def main() -> int:
    ed_selftest()
    print("Ed25519 RFC 8032 自检通过")

    if os.path.exists(ROOT):
        _force_rmtree(ROOT)
    os.makedirs(WORKTREE_PARENT, exist_ok=True)
    prod_jobs = os.path.join(ROOT, "prod", "jobs")

    # ================================================================
    # S1 真实领物：取件 -> 复检 -> 归还（沿用既有哈希链柜/站）
    # ================================================================
    h1("S1 正式柜真实领物：取件 -> 复检 -> 归还，回条逐条上哈希链")
    cabinet = Cabinet(ROOT, "prod", "vault-main")
    station = ReinspectStation(ROOT, "prod", "reinspect-1")
    cabinet.load_items(
        {
            "ITEM-A": {"allowed_receiver": "GROUP-A"},
            "ITEM-B": {"allowed_receiver": "GROUP-A"},
        }
    )
    router = Router(ROOT)
    r1 = Runner(ROOT, prod_jobs, "JOB-R1",
                order("WO-2001", "ITEM-A", "GROUP-A", "合成器材例行领用"),
                "prod", router)
    r1.run()
    take_receipt = r1._receipt_of("take")
    check_receipt = r1._receipt_of("check")
    print("取件回条：", take_receipt["receipt_id"])
    print("复检回条：", check_receipt["receipt_id"])

    # 正式归还（同一天的实取凭据闭环）。用从磁盘重载的柜实例，
    # 因为 Runner 经 Router 写入后，开局的内存对象已过期。
    return_receipt = Cabinet(ROOT, "prod", "vault-main").give_back(
        {
            "idempotency_key": "return-WO-2001",
            "intent_digest": "manual-return",
            "ticket": {
                "order_id": "WO-2001",
                "item_id": "ITEM-A",
                "receiver": "GROUP-A",
            },
        }
    ).data
    print("归还回条：", return_receipt["receipt_id"])
    # 内存对象在 Router 调用后会过期，从磁盘重新加载再验（与既有 demo 同约定）
    check(Cabinet(ROOT, "prod", "vault-main").verify() == []
          and ReinspectStation(ROOT, "prod", "reinspect-1").verify() == [],
          "柜/站台账哈希链全部可验")
    check(Cabinet(ROOT, "prod", "vault-main").state["dispatched"] == 1,
          "实际领出计数 = 1")

    # ================================================================
    # S2 抽事实、成分离的附言账
    # ================================================================
    h1("S2 抽最小事实成班次档案；私人附言分账登记并带到期日")
    registry = FactRegistry(os.path.join(ROOT, "archive"))
    officer = PurgeOfficer(registry, ROOT)
    f_cab = officer.ingest_service_receipts("prod", "vault-main")
    f_station = officer.ingest_service_receipts("prod", "reinspect-1")
    all_fact_ids = f_cab + f_station
    print("登记事实：", all_fact_ids)
    check(registry.verify_chain() == [], "事实账哈希链完整")
    check(registry.leak_audit() == [], "事实账初始无任何附言字段")

    dossier = officer.build_order_dossier("WO-2001")
    print(json.dumps(dossier, ensure_ascii=False, indent=2))
    check(len(dossier["take_fact_ids"]) == 1
          and len(dossier["check_fact_ids"]) == 1
          and len(dossier["return_fact_ids"]) == 1,
          "班次档案链接复检、领出、归还各一条事实")
    take_fact_id = dossier["take_fact_ids"][0]
    check_fact_id = dossier["check_fact_ids"][0]

    # 私人附言：一条清退日到期（必须删），一条更晚到期（必须留）
    secret_text = "内部备注：ITEM-A 调校参数 V7，仅限本组，勿外传"
    registry.attach_note(take_fact_id, secret_text,
                         expires_at=CLEANUP_DAY, author="CLERK-1")
    keep_text = "长期备注：器材编号映射表位置（未到期）"
    registry.attach_note(check_fact_id, keep_text,
                         expires_at=DAY_AFTER, author="CLERK-1")
    check(registry.get_note(take_fact_id)["text"] == secret_text,
          "到期前附言确实在柜")
    # 事实账里物理上找不到附言原文
    facts_blob = json.dumps(registry.facts(), ensure_ascii=False)
    check(secret_text not in facts_blob and "调校参数" not in facts_blob,
          "附言原文从不出现在事实账（事实/附言分账）")

    # ================================================================
    # S3 Git 留清退前旧版工作树（在 runtime 内的独立临时仓库里演示）
    # ================================================================
    h1("S3 Git 留存：清退前提交打 tag，检出只读旧版工作树")
    # 案件仓库：把「档案」作为受版本控制的内容根，工作树检出到仓库外
    case_content = os.path.join(DEMO_REPO, "archive_snapshot")
    os.makedirs(case_content, exist_ok=True)
    git = GitArchive(DEMO_REPO, WORKTREE_PARENT)
    git.init()
    # 清退前快照：把事实账 + 全部附言（含到期那条）拷进案件仓库
    snapshot_dir = os.path.join(case_content, "archive")
    shutil.copytree(registry.root, snapshot_dir)
    pre_commit = git.commit_and_tag(
        "pre-purge-retention", "清退前快照：含未到期与到期附言",
        add_path=".")
    print("清退前提交：", pre_commit[:12])
    old_tree = git.add_readonly_worktree("pre-purge-retention",
                                         "retention-pre-purge")
    print("只读旧版工作树：", old_tree)
    old_note = os.path.join(old_tree, "archive_snapshot", "archive",
                            "notes", f"{take_fact_id}.json")
    check(os.path.exists(old_note), "旧版工作树保留清退前附言（审计可查）")
    check(not os.access(old_note, os.W_OK), "旧版工作树文件只读")

    # ================================================================
    # S4 查档柜：凭照、许用字段、出只含许用内容的证明
    # ================================================================
    h1("S4 查档柜出证：凭照 + 案件许用字段，公开证明只含许用内容")
    registrar = Registrar(os.path.join(ROOT, "desk"), registry)
    # 甲的案件只允许披露这几个客观字段；receiver 不在许可清单里
    allowed = ["kind", "order_id", "item_id", "service", "receipt_id", "ts"]
    registrar.enroll_subject("USER-JIA", "甲", allowed)
    try:
        registrar.enroll_subject("BAD", "越权", ["receiver", "purpose"])
        check(False, "非许用字段应被凭照登记拒绝")
    except CredentialError:
        check(True, "案件字段白名单拦截越权披露字段")

    cred = registrar.issue_credential(
        "USER-JIA", [take_fact_id], scope_note="WO-2001 领物事实")
    print("证明编号：", cred.id)
    disclosed = cred.env["payload"]["facts"][0]
    print("披露内容：", json.dumps(disclosed, ensure_ascii=False))
    check("receiver" not in disclosed and "purpose" not in disclosed,
          "证明只含许用字段，领用组/用途等不外发")
    check(cred.env["payload"]["fact_refs"] == [take_fact_id],
          "公开证明只引用事实号，不引用任何附言")
    check(cred.verify_signature(registrar.public_key), "核验台签名为真")

    # 普通合规结案应发得出：复检事实也能独立出证
    cred_check = registrar.issue_credential(
        "USER-JIA", [check_fact_id], scope_note="WO-2001 复检事实")
    check(cred_check.id != cred.id, "普通合规结案可正常出证（独立编号）")

    # ================================================================
    # S5 清退日：真删到期附言
    # ================================================================
    h1("S5 清退日：到期备注物理删除并立墓碑，事实账一字节不动")
    chain_before = [f["chain_hash"] for f in registry.facts()]
    purge_result = officer.purge(CLEANUP_DAY)
    print(json.dumps({k: v for k, v in purge_result.items()
                      if k != "purged"}, ensure_ascii=False, indent=2))
    chain_after = [f["chain_hash"] for f in registry.facts()]
    check(chain_before == chain_after, "清退后事实哈希链逐项不变")
    check(registry.get_note(take_fact_id) is None, "到期附言已真删除（读不回）")
    note_path = os.path.join(registry.notes_dir, f"{take_fact_id}.json")
    check(not os.path.exists(note_path), "附言文件从工作树消失")
    check(registry.get_note(check_fact_id) is not None,
          "未到期附言保留")
    tombs = registry.tombstones()
    check(len(tombs) == 1 and tombs[0]["state"] == "PURGED",
          "墓碑标记 PURGED 且不含原文")
    check("text" not in tombs[0] and secret_text not in json.dumps(tombs),
          "墓碑不含附言原文，无法据此还原私料")
    check(purge_result["chain_problems"] == []
          and purge_result["leak_problems"] == [],
          "清退后账链完整、登记处自检无泄漏")

    # 清退后再同步快照并提交：案件仓库主工作树已无到期附言；
    # 旧版工作树仍钉在 pre-purge tag，两者经同一事实哈希对照。
    shutil.rmtree(snapshot_dir)
    shutil.copytree(registry.root, snapshot_dir)
    git.commit_and_tag("post-purge-retention",
                       "清退后：到期附言已删，事实账不变", add_path=".")
    post_note = os.path.join(case_content, "archive", "notes",
                             f"{take_fact_id}.json")
    check(not os.path.exists(post_note),
          "案件仓库当前版本已无到期附言，仅旧版工作树可查")
    verifier = PublicVerifier(registrar)

    # ================================================================
    # S6 离柜离线重放旧证
    # ================================================================
    h1("S6 离柜离线重放：持证人只凭信封内公钥自行验真")
    envelope_file = os.path.join(registrar.cred_dir, f"{cred.id}.json")
    # 模拟把凭据文件拷到完全脱离查档柜的环境
    offline_env = json.loads(json.dumps(read_json(envelope_file)))
    offline_result = offline_verify(offline_env)
    print(json.dumps(offline_result, ensure_ascii=False, indent=2))
    check(offline_result["signature_valid"], "离线环境验签通过（无需连核验台）")
    # 篡改任何字节即验不过
    tampered = json.loads(json.dumps(offline_env))
    tampered["payload"]["facts"][0]["item_id"] = "ITEM-FORGE"
    check(not offline_verify(tampered)["signature_valid"],
          "离线环境识别被篡改的凭据")
    # 旧凭据编号清退后仍可在公开核验台查询
    viewed = verifier.verify(cred.id)
    check(viewed["signature_valid"] and viewed["status"] == "ACTIVE",
          "旧凭据编号清退后仍可查且有效")

    # ================================================================
    # S7 勘误：乙提交合规勘误，原证仍证明当时事实
    # ================================================================
    h1("S7 勘误共存：合规勘误覆盖公开描述，原证明仍背书当时事实")
    registrar.enroll_subject("USER-YI", "乙", allowed)
    # 原证明的一条公开描述等待勘误：scope_note 属描述性字段，可勘
    correction = registrar.issue_correction(
        "USER-YI", cred.id,
        corrected_fields={"scope_note": "WO-2001 领物事实（描述勘误：器材类别订正）"},
        justification="公开描述措辞勘误，不涉及客观事实")
    print("勘误编号：", correction.id)
    view_orig = verifier.verify(cred.id)
    view_corr = verifier.verify(correction.id)
    print("原证状态：", view_orig["status"], "| 勘误状态：", view_corr["status"])
    check(view_orig["status"] == "SUPERSEDED",
          "原证明描述被勘误覆盖（SUPERSEDED），但未被撤销")
    check(view_orig["endorsement"]["valid_for_historical_fact"],
          "原证明仍可当作当时事实的有效见证")
    check(view_corr["endorsement"]["original_still_proves_fact"],
          "勘误承认原事实哈希未变，不替代原证的事实见证")
    check(view_corr["endorsement"]["can_reinstate_revoked"] is False,
          "勘误不能给被撤销的原证翻案")
    check(view_orig["endorsement"]["description_authoritative_doc"] == correction.id,
          "描述以最新勘误为准，事实仍以原证引用的事实哈希为准")
    # 勘误不得改客观标识
    try:
        registrar.issue_correction(
            "USER-YI", cred_check.id, {"item_id": "ITEM-Z"}, "试图改件号")
        check(False, "改客观标识的勘误应被拒绝")
    except CredentialError:
        check(True, "勘误字段闸门拦截客观标识篡改")

    # ================================================================
    # S8 撤销范围、事实范围查询、查阅等级
    # ================================================================
    h1("S8 只撤本次实际领出；查事实范围；降查阅等级后不再外发")
    # 复检证明不是 take，撤销必须被拒
    try:
        registrar.revoke_credential(cred_check.id, "误撤复检证明")
        check(False, "非领出类证明不应能撤销")
    except CredentialError:
        check(True, "撤销范围限定为实际领出（take）证明")
    # 只撤本次实际领出的那张
    registrar.revoke_credential(cred.id, "WO-2001 领出凭据依请求撤销")
    view_revoked = verifier.verify(cred.id)
    check(view_revoked["status"] == "REVOKED", "领出证明已撤销")
    # 事实仍在账、哈希不变；撤的是凭据不是事实
    scope = view_revoked["fact_scope"]["facts"][0]
    check(scope["still_in_registry"] and scope["hash_unchanged"],
          "撤销凭据不影响事实：事实仍在账且哈希未变")
    check(view_revoked["endorsement"]["valid_for_historical_fact"] is False,
          "已撤销凭据不再为事实背书")
    # 关联勘误不能让撤销证复活
    view_corr2 = verifier.verify(correction.id)
    check(view_corr2["endorsement"]["original_still_proves_fact"] is False,
          "原证撤销后，勘误无法让其重新背书")

    # 把甲的查阅等级降为仅本人：公开出口关闭，不再外发原凭据类新证
    registrar.set_access_tier("USER-JIA", TIER_SELF_ONLY)
    try:
        registrar.issue_credential("USER-JIA", [take_fact_id], "降级后再出证")
        check(False, "SELF_ONLY 等级下公开出证应被拒绝")
    except CredentialError:
        check(True, "本人查阅等级降为 SELF_ONLY 后，公开凭据不再外发")
    # 事实与已发凭据仍可核验，只是不能再以甲的名义出新公开证
    check(verifier.verify(cred_check.id)["signature_valid"],
          "降级不影响既有凭据的独立验真")
    registrar.set_access_tier("USER-JIA", TIER_PUBLIC)  # 复原以便后续阶段

    # ================================================================
    # S9 当天一轮深核 + 离柜重放
    # ================================================================
    h1("S9 当天唯一一轮深核：出深核证，离柜后自行重放")
    att1 = registrar.deep_verify(cred_check, CLEANUP_DAY)
    att2 = registrar.deep_verify(cred_check, CLEANUP_DAY)
    print("深核证：", att1.id, "| 同日再核：", att2.id)
    check(att1.id == att2.id, "同一天同一证只有一轮深核（重放回原证）")
    att3 = registrar.deep_verify(cred_check, DAY_AFTER)
    check(att3.id != att1.id, "次日可再出一轮深核证")
    att_view = verifier.verify(att1.id)
    check(att_view["signature_valid"]
          and att_view["attestation"]["target"] == cred_check.id,
          "深核证可验且指向被核凭据")
    # 深核证离线重放；此时柜内关联私料已删
    offline_att = offline_verify(json.loads(json.dumps(att1.env)))
    check(offline_att["signature_valid"], "深核证离柜离线重放通过")
    check(registry.get_note(take_fact_id) is None,
          "深核时柜内关联私料确已删除")
    # 已撤销凭据不能通过深核
    try:
        registrar.deep_verify(cred, CLEANUP_DAY)
        check(False, "已撤销凭据不应通过深核")
    except CredentialError:
        check(True, "深核拒绝已撤销凭据")

    # ================================================================
    # S10 公开结果无到期备注 + 全链终检
    # ================================================================
    h1("S10 终检：公开结果找不到到期备注，普通结案仍可出证")
    leak = verifier.leak_scan()
    print(json.dumps(leak, ensure_ascii=False, indent=2))
    check(leak["clean"], "全部公开凭据/状态账无附言原文、无已删附言索引")
    check(leak["all_tombstones_are_purged"] and leak["purged_note_count"] == 1,
          "清退墓碑齐全且均为 PURGED")
    # 公开侧任何文件都搜不到到期备注的特征词
    public_blob = ""
    for sub in ("desk", "archive"):
        for dirpath, _d, files in os.walk(os.path.join(ROOT, sub)):
            for f in files:
                if f.endswith(".json") or f.endswith(".jsonl"):
                    with open(os.path.join(dirpath, f), encoding="utf-8") as fh:
                        public_blob += fh.read()
    check("调校参数" not in public_blob and "V7" not in public_blob,
          "公开目录全文检索不到到期备注特征词")

    # 普通合规结案：新请求人凭有效凭照仍能正常出证
    registrar.enroll_subject("USER-BING", "丙", allowed)
    normal_cred = registrar.issue_credential(
        "USER-BING", dossier["return_fact_ids"], "WO-2001 归还事实结案")
    check(verifier.verify(normal_cred.id)["status"] == "ACTIVE",
          "普通合规结案证明正常签发且有效")

    # 链终检
    check(registry.verify_chain() == [], "事实账最终哈希链完整")
    check(registrar.verify_status_chain() == [], "凭据状态账哈希链完整")
    check(Cabinet(ROOT, "prod", "vault-main").verify() == []
          and ReinspectStation(ROOT, "prod", "reinspect-1").verify() == [],
          "原始柜/站台账哈希链完整")
    # 旧版工作树仍可独立核对清退前全貌
    wt = git.list_worktrees()
    check(any(w.get("worktree") == old_tree for w in wt),
          "Git 旧版工作树持续在位，可独立核对清退前档案")

    print("\n" + "=" * 74)
    print(f"全部 {STEP} 条断言通过。清退与出证演练完成。")
    print("=" * 74)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
