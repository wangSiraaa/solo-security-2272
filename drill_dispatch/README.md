# 值班发件安全演练（可重放）

把一次真实业务记录带进演练室重放，而**不是**再次处置实物的授权。
生产域与演练域各用一个本地目录模拟，外部保管柜/复检站被实现为
带独立序号、不可倒退计数与哈希链台账的“小程序”。

## 运行

```bash
# 端到端演练（38 条断言，覆盖题面全部场景）
python3 drill_dispatch/demo.py

# 清退与出证端到端演练（51 条断言，见下文「清退演练」）
python3 drill_dispatch/demo_retention.py

# 安全不变量单元测试
python3 -m unittest drill_dispatch.tests.test_safety -v
python3 -m unittest drill_dispatch.tests.test_retention -v

# 验收员 CLI
python3 -m drill_dispatch.cli --root drill_dispatch/runtime counters
python3 -m drill_dispatch.cli --root drill_dispatch/runtime cabinets
python3 -m drill_dispatch.cli --root drill_dispatch/runtime service prod vault-main
python3 -m drill_dispatch.cli --root drill_dispatch/runtime job drill_dispatch/runtime/drill/jobs JOB-D1
python3 -m drill_dispatch.cli --root drill_dispatch/runtime verify-chain drill_dispatch/runtime/prod/jobs JOB-P3
python3 -m drill_dispatch.cli --root drill_dispatch/runtime set-fault <job> take timeout-once
python3 -m drill_dispatch.cli --root drill_dispatch/runtime evidence
```

## 架构决策（题面二选一的取舍）

采用 **方案二：演练域替身柜**，并保留方案一的因果日志作为崩溃恢复基础。

- **切域点**：作业进程调用外部小程序的**第一道交接之前**。
  `Router._resolve` 按作业域解析服务，演练作业只在 `runtime/drill/`
  下找替身柜，物理上拿不到 `runtime/prod/` 的句柄。
- **替身柜来源**：正式柜作业前快照（`baseline_snapshot.json`），
  替身柜以快照哈希为创世锚点，序号 `seq` 与已发件计数 `dispatched`
  从 0 独立起算，在本域真实执行取/退动作。
- **正式出口切断**：`prod/SEALED` 封存标志存在期间，任何正式域调用
  fail-closed；演练域引用未登记的服务名（缓存里残留的正式柜名）
  同样 fail-closed，不存在“悄悄落到正式柜”的路径。
- **历史回条**：复制进 `runtime/evidence/`，文件 `0444` 只读，
  附 SHA-256 清单；角色是历史见证，不参与任何新作业的初态判定。

### 缺回执怎么处理

1. 每次外部调用前先 fsync 落 `INTENT`（含确定性幂等键、意图摘要），
   回调/错误后落 `OBSERVATION`；
2. 超时只表示“结果未知”，重试沿用**原幂等键**，服务端命中幂等
   直接返回原回条，序号与计数不动；
3. 重试有界（3 次），耗尽后置 `UNKNOWN` 停手，悬置 INTENT 保留，
   由人工查台账或后续恢复流程按幂等键重查——禁止把未知当失败重发；
4. 崩溃重启时 `resume_after_crash` 捡起无配对 OBSERVATION 的 INTENT，
   严格沿用原请求重放。

### 缓存里的正式柜名怎么处理

演练工单仍写正式服务名（贴近真实缓存），由 Router 的
`domain_aliases` 显式映射到替身名；映射缺失即拒绝，
杜绝“名字一样就打到正式柜”的隐式行为。

## 为什么正式发件柜绝不能多吐一张单

一张回条就是一次实物领出的法律/业务凭证，发件计数是不可倒退的事实。
多吐一张会造成：同一物件两次“合法出库”、账实不符、领用责任无法追溯。
本系统用三重机制保证至多一次真实发件：

1. **服务端幂等键**：重放请求在业务校验之前先查幂等，命中即回原回条；
2. **不可倒退计数**：`dispatched` 只在新取件落账时 +1，回退/重放均不动；
3. **因果日志 + 哈希链**：每条 INTENT/OBSERVATION 与台账记录可验链，
   任何重复发件或事后篡改都会在验链/证据核验中暴露。

## 目录结构

```
runtime/
├── prod/                 # 正式域（演练期 SEALED，只读）
│   ├── vault-main/       # 正式保管柜：state.json + ledger.jsonl + receipts/
│   ├── reinspect-1/      # 正式复检站
│   ├── jobs/<JOB>/       # 作业因果日志 journal.jsonl、领物条 slip.json
│   └── baseline_snapshot.json
├── drill/                # 演练域：替身柜/替身站，独立序号与计数
│   ├── shadow-vault-N/
│   ├── shadow-reinspect/
│   └── jobs/<JOB>/
├── evidence/             # 只读历史回条 + 哈希清单 manifest.json
├── fault_policy.json     # 故障注入策略（可随时调整模拟返回）
└── drill_conclusion.md   # 给操作员的演练结论（含可验证范围）
```

## 模块

| 文件 | 职责 |
| --- | --- |
| `codec.py` | 规范化哈希、原子写、JSONL 追加、哈希链原语 |
| `external.py` | 保管柜/复检站：序号、幂等回条、不可倒退计数、台账验链 |
| `journal.py` | 作业因果日志（INTENT/OBSERVATION/LIFECYCLE）与领物条 |
| `router.py` | 域守卫、服务名映射、故障注入（超时/崩溃）、fail-closed |
| `runner.py` | 取件→复检→签条执行器，超时重试与崩溃恢复 |
| `drillmaster.py` | 封存、快照替身柜、证据封存、改单初态声明校验 |
| `inspector.py` | 验收员查询、验链、结论出单 |
| `cli.py` | 命令行入口 |
| `demo.py` | 端到端演练脚本 |
| `tests/test_safety.py` | 8 项安全不变量测试 |

---

# 清退演练：私人备注到期清退 + 公开出证

到了按期清理私人备注的日子，仍须能证明过去真正借过哪类合成器材。
本系统在既有哈希链柜/站之上，加一条**只存事实、不存附言**的账链，
配合 Ed25519 签名凭据，做到「私料真删、事实可证、旧证可验、勘误可分」。

## 隐喻到实体的对照

| 题面隐喻 | 系统实体 |
| --- | --- |
| 签过的场次凭据 | 柜/站哈希链台账上的 take/check/return 回条 |
| 借过哪类合成器材（事实） | `registry.py` 从回条白名单抽取的最小事实 `facts.jsonl` |
| 记录内的私人备注/附言 | `notes/<fact_id>.json`，独立成文件、带到期日，不进事实账 |
| 清退日 | 到期判断时钟 `as_of`（演示固定 2026-12-05，可重放） |
| Git 旧版工作树 | tag `pre-purge-retention` + 只读 `git worktree` |
| 查档柜 | `credentials.py` 的 `Registrar`：凭照、许用字段、密钥、状态账 |
| 请求人凭照 | `enroll_subject` 登记的身份 + 可披露字段白名单 |
| 当天能出证的核验台 | 同一 `Registrar`，私钥不出柜、公钥随凭据分发 |
| 只含许用内容的证明 | 白名单投影后的签名凭据 `CRED-xxxxxx` |
| 允许保留的更正 | 勘误凭据 `CORR-xxxxxx`，只改描述、不改客观标识 |
| 当天一轮深核 | `deep_verify`，每天每证至多一轮，出 `ATT-xxxxxx` |
| 离柜后自行重放 | `offline_verify`：仅凭据信封 + 内嵌公钥，纯标准库验签 |

## 事实与附言为什么必须分账

- `facts.jsonl` 只放客观动作（谁的单、哪件、哪张回条、什么时间），
  白名单之外的字段（回条里的 `purpose`、私人 `text`）从源头进不来；
- 每条事实有 `fact_hash`（内容哈希）与 `chain_hash`（哈希链），
  事后改一个字节就会在 `verify_chain()` 暴露；
- 附言单独成文件并挂到期日。**清退 = 物理删除 note 文件 + 写墓碑**，
  事实账一个字节都不动；墓碑只留 note_id/旧哈希/删除时间，不含原文，
  公开侧拿到墓碑也还原不出私料。

## 公开凭据为什么不会指回已删内容

- 凭据载荷只引用 `fact_refs`（事实号）与 `fact_hashes`，
  绝不出现附言文件路径、note_id 或附言原文；
- `PublicVerifier.leak_scan()` 扫描全部公开凭据、深核证与状态账，
  一旦发现附言原文、已删 note_id 或其旧哈希即报泄漏；
- 清退前全貌只存在于**独立的只读 Git 工作树**，该目录被 `.gitignore`
  排除、不进公开凭据，因此公开侧没有任何索引能指回它。

## 旧证与勘误怎样共存、谁替谁背书

- 原证明背书**当时事实**（引用的 `fact_hash` 永不变）；
- 勘误只覆盖**公开描述**（如 `scope_note` 措辞），客观标识
  （单号/件号/回条号/时间/类型/服务）禁止勘误；
- 出勘误后原证状态为 `SUPERSEDED`（描述被覆盖）而非 `REVOKED`，
  仍是当时事实的有效见证；描述以最新勘误为准，事实仍以原证为准；
- 勘误**不能给被撤销的原证翻案**：原证一旦 `REVOKED`，
  关联勘误的 `original_still_proves_fact` 即为 false；
- 撤销只针对「实际领出（take）」证明，复检/归还证明不可撤销；
  撤销的是凭据资格，事实仍在账、哈希不变。

## 查阅等级

- `PUBLIC`：可正常出公开证明；
- `SELF_ONLY`：仅本人可查，公开出证出口直接关闭，
  但既有凭据的离线验真不受影响（签名一旦成立就独立可验）。

## Ed25519 为什么是纯 Python 实现

`ed25519.py` 按 RFC 8032 实现，零第三方依赖、不 fork openssl，
持证人在只有标准库的环境里也能离线验签；`selftest()` 用 RFC 官方
TEST 1/2 向量做字节级核对。密钥 32 字节种子，公钥随每个凭据信封分发。

## 清退模块

| 文件 | 职责 |
| --- | --- |
| `ed25519.py` | 纯 Python Ed25519 签名/验签（RFC 8032），离线可验 |
| `registry.py` | 事实账（哈希链）+ 附言分账 + 到期清退 + 墓碑 + 防泄漏自检 |
| `credentials.py` | 查档柜：凭照/字段白名单/密钥/凭据/勘误/撤销/查阅等级/深核 |
| `verifier.py` | 公开核验：编号查询、状态辨别、旧证与勘误背书关系、泄漏扫描 |
| `retention.py` | 回条抽事实、班次档案组装、Git 旧版工作树留存、清退编排 |
| `demo_retention.py` | 清退与出证端到端演练（51 条断言） |
| `tests/test_retention.py` | 18 项清退/出证安全不变量测试 |

## 清退相关 CLI

```bash
RT=drill_dispatch/runtime_retention
python3 -m drill_dispatch.cli ret-facts $RT/archive           # 事实账 + 验链
python3 -m drill_dispatch.cli ret-purge $RT/archive <as_of>   # 到期清退
python3 -m drill_dispatch.cli ret-verify $RT/desk $RT/archive CRED-000001
python3 -m drill_dispatch.cli ret-leak  $RT/desk $RT/archive  # 公开件防泄漏
```

## 清退演练的十个阶段

S1 真实领物（取件→复检→归还，回条上链）→ S2 抽事实、附言分账 →
S3 Git 留只读旧工作树 → S4 凭照 + 白名单出证 → S5 清退日真删附言 →
S6 离柜离线重放旧证 → S7 合规勘误与原证共存 → S8 撤销范围/事实范围/查阅等级 →
S9 当天一轮深核 + 离柜重放 → S10 公开结果零备注、普通结案仍可出证。
