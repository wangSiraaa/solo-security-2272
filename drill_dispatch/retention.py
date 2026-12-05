"""清退编排与 Git 旧版工作树留存。

两件事一起做，但作用面严格分开：
- 事实侧：从保管柜/复检站的真实回条（已在各自哈希链上）抽取最小事实，
  登记进 facts.jsonl，形成可独立核对的班次档案；
- 附言侧：到期的私人备注物理删除并立墓碑，事实账一字节不动。

Git 留存（题面"用 Git 留一处旧版工作树"）：
- 清退前把整棵 runtime 提交到主分支并打 tag pre-purge；
- 用 `git worktree add` 在仓库旁检出一个只读旧版工作树，
  审计员可在其中看到清退前的全貌（含附言）；
- 公开核验台只服务清退后的主工作树；旧树路径不进入任何公开凭据，
  因此公开侧无法借索引指回已删内容。
"""
from __future__ import annotations

import os
import shutil
import subprocess

from .codec import ensure_dir, now_ts, read_json
from .external import Cabinet, ReinspectStation
from .registry import CHECK, RETURN, TAKE, FactRegistry, RegistryError


class GitError(Exception):
    pass


def _git(repo_dir: str, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", repo_dir, *args],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise GitError(f"git {' '.join(args)} 失败：{proc.stderr.strip()}")
    return proc.stdout.strip()


class GitArchive:
    """在数据仓库里留一处清退前的只读旧版工作树。"""

    def __init__(self, repo_dir: str, worktree_parent: str):
        self.repo_dir = ensure_dir(repo_dir)
        self.worktree_parent = ensure_dir(worktree_parent)

    def init(self) -> None:
        """初始化独立案件仓库（本地配置身份，不依赖全局 git 配置）。"""
        if not os.path.isdir(os.path.join(self.repo_dir, ".git")):
            _git(self.repo_dir, "init", "-b", "main")
            _git(self.repo_dir, "config", "user.name", "drill-archivist")
            _git(self.repo_dir, "config", "user.email", "archivist@drill.local")
            _git(self.repo_dir, "config", "commit.gpgsign", "false")

    def commit_and_tag(self, tag: str, message: str,
                       add_path: str | None = None,
                       force_add: bool = False) -> str:
        if add_path:
            cmd = ["add", "--"]
            if force_add:
                cmd.insert(1, "-f")
            _git(self.repo_dir, *cmd, add_path)
        # 没有变化也要能打标签：允许空提交
        _git(self.repo_dir, "commit", "--allow-empty", "-m", message)
        commit = _git(self.repo_dir, "rev-parse", "HEAD")
        _git(self.repo_dir, "tag", "-f", tag, commit)
        return commit

    def add_readonly_worktree(self, tag: str, worktree_name: str) -> str:
        path = os.path.join(self.worktree_parent, worktree_name)
        if os.path.exists(path):
            # 可能是上次中断留下的只读残留：恢复写位后清理，再重新检出
            self.remove_worktree(worktree_name)
        ensure_dir(self.worktree_parent)
        _git(self.repo_dir, "worktree", "add", "--detach", path, tag)
        # 只读：审计可看不可改（目录位去掉写位，文件本身随版本库内容）
        for root, dirs, files in os.walk(path):
            os.chmod(root, 0o555)
            for f in files:
                os.chmod(os.path.join(root, f), 0o444)
        return path

    def list_worktrees(self) -> list[dict]:
        out = []
        for line in _git(self.repo_dir, "worktree", "list",
                         "--porcelain").split("\n\n"):
            entry = {}
            for ln in line.splitlines():
                key, _, val = ln.partition(" ")
                entry[key] = val
            if "worktree" in entry:
                out.append(entry)
        return out

    def remove_worktree(self, worktree_name: str) -> None:
        """先在 git 里摘除登记，再恢复写位并强制删除（只读树也能清干净）。"""
        path = os.path.join(self.worktree_parent, worktree_name)
        if not os.path.exists(path):
            subprocess.run(
                ["git", "-C", self.repo_dir, "worktree", "prune"],
                capture_output=True, text=True,
            )
            return
        # git 摘除登记（即便报错也继续做文件系统级清理）
        subprocess.run(
            ["git", "-C", self.repo_dir, "worktree", "remove", "--force", path],
            capture_output=True, text=True,
        )
        self._force_writable(path)
        shutil.rmtree(path, ignore_errors=False)
        subprocess.run(
            ["git", "-C", self.repo_dir, "worktree", "prune"],
            capture_output=True, text=True,
        )

    @staticmethod
    def _force_writable(path: str) -> None:
        """递归恢复写位，让只读工作树可被删除。"""
        for root, dirs, files in os.walk(path, topdown=False):
            for f in files:
                try:
                    os.chmod(os.path.join(root, f), 0o644)
                except OSError:
                    pass
            for d in dirs:
                try:
                    os.chmod(os.path.join(root, d), 0o755)
                except OSError:
                    pass
        try:
            os.chmod(path, 0o755)
        except OSError:
            pass


class PurgeOfficer:
    """把回条事实抽出来登记，再按到期日清退附言。"""

    def __init__(self, registry: FactRegistry, data_root: str):
        self.registry = registry
        self.data_root = data_root

    def _service(self, domain: str, name: str):
        state = read_json(os.path.join(
            self.data_root, domain, name, "state.json"))
        if state["kind"] == "cabinet":
            return Cabinet(self.data_root, domain, name)
        return ReinspectStation(self.data_root, domain, name)

    def ingest_service_receipts(self, domain: str, name: str) -> list[str]:
        """把一个服务台账里的全部真实回条抽成事实，返回事实号列表。"""
        svc = self._service(domain, name)
        chain_problems = svc.verify()
        if chain_problems:
            raise RegistryError(
                f"服务 {domain}/{name} 哈希链不可验，拒绝抽事实：{chain_problems}"
            )
        fact_ids = []
        kind_map = {"take": TAKE, "return": RETURN, "check": CHECK}
        for action in svc.actions():
            receipt = read_json(os.path.join(
                svc.receipt_dir,
                f"{action['seq']:06d}-{action['kind']}.json",
            ))
            fact = self.registry.register_fact(
                kind_map[action["kind"]], receipt)
            fact_ids.append(fact.fact_id)
        return fact_ids

    def build_order_dossier(self, order_id: str) -> dict:
        """组成一条可独立核对的班次档案：复检 -> 领出 -> 归还，全走事实号。"""
        facts = self.registry.facts_of_order(order_id)
        by_kind = {}
        for f in facts:
            by_kind.setdefault(f["kind"], []).append(f["fact_id"])
        take_ids = by_kind.get(TAKE, [])
        if not take_ids:
            raise RegistryError(f"工单 {order_id} 没有实际领出事实，不能成档")
        return {
            "order_id": order_id,
            "check_fact_ids": by_kind.get(CHECK, []),
            "take_fact_ids": take_ids,
            "return_fact_ids": by_kind.get(RETURN, []),
            "fact_hashes": [f["fact_hash"] for f in facts],
            "assembled_at": now_ts(),
        }

    def purge(self, as_of: str) -> dict:
        """到期清退 + 清退后自检（账链、防泄漏）。"""
        before = len(self.registry.tombstones())
        result = self.registry.purge_due_notes(as_of)
        result["chain_problems"] = self.registry.verify_chain()
        result["leak_problems"] = self.registry.leak_audit()
        result["remaining_live_notes"] = [
            n for n in os.listdir(self.registry.notes_dir) if n.endswith(".json")
        ]
        result["new_tombstones"] = len(self.registry.tombstones()) - before
        return result
