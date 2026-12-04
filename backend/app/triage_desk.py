"""分拣台首页（/desk）领域层。

分拣台首页是 ``frontend/public/desk/index.html``，对应 ``/api/triage/*`` 接口，
使用独立的 sqlite 库（环境变量 ``TRIAGE_DB``，默认 ``runtime/triage.sqlite3``），
与 ``app/store.py`` 的 18 模块 JSON 仓库互不干扰。

四张表承载本次新增的「撤销复核凭据」能力：

- ``feedback``：每条预测/反馈，``id`` 即分拣台编号（场景中的 8/12/13/14 号）。
  ``suggested/score/example`` 是原机器建议与命中样本，撤销人工确认时绝不清除。
- ``review_decisions``：每次「保存复核」产生一条只追加的复核决定，
  撤销只把该决定置为 ``revoked``，不删除、不影响其他编号的同文证据。
- ``revocation_credentials``：撤销凭据。一个被撤销的复核决定对应唯一凭据，
  重复撤销幂等返回同一凭据，只登记一次。
- ``prediction_receipts``：预测受理时冻结的取样回执——当时实际读取了哪些来源
  （内置样本 / 哪条人工复核决定、什么人工主题、是否有效），旧预测永远保留当时回显。

之后的预测只读取 ``status='active'`` 的复核决定；撤销状态落库，重启后依然生效。
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
from typing import Any, Iterator

# 分拣台固定的五个主题与内置样本（与前端主题下拉一致）。
SAMPLES: dict[str, list[str]] = {
    "播放体验": [
        "视频播放时画面卡顿没有声音",
        "暂停后重新播放音频会断断续续",
        "调整播放速度以后字幕不同步",
        "播放器一直缓冲，进度条无法拖动",
    ],
    "账户登录": [
        "换了手机号以后登录收不到验证码",
        "账户登录提示验证码过期",
        "找回密码后账号无法登录",
        "登录页面验证身份后又跳回登录页",
    ],
    "内容检索": [
        "搜索关键词没有对应结果",
        "搜索结果翻页后重复出现",
        "筛选日期以后找不到文章",
        "检索内容时建议词和标题不匹配",
    ],
    "支付退款": [
        "支付完成但订单显示未付款",
        "申请退款后一直处理中",
        "退款金额与实际支付不一致",
        "信用卡已经扣款但交易失败",
    ],
    "账户安全": [
        "账号疑似被盗异地登录提醒",
        "修改密码后绑定的设备全部掉线",
        "人脸识别认证通过后提示版本过低",
        "短信验证码被拦截仍未登录成功",
    ],
}

# 与历史实现一致的置信度门槛。
MIN_CONFIDENCE = 0.18
MARGIN = 0.055

DECISION_ACTIVE = "active"
DECISION_REVOKED = "revoked"
RECEIPT_ACCEPTED = "accepted"   # 已受理、取样回执已冻结，最终建议尚未交付
RECEIPT_DELIVERED = "delivered"  # 最终建议已交付（普通 predict 当场交付）


class TriageDeskError(Exception):
    """领域错误，携带建议的 HTTP 状态码。"""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def now_text() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def db_path() -> Path:
    path = Path(os.environ.get("TRIAGE_DB", "runtime/triage.sqlite3"))
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def connect() -> sqlite3.Connection:
    db = sqlite3.connect(db_path(), timeout=10)
    db.row_factory = sqlite3.Row
    ensure_schema(db)
    return db


@contextmanager
def session() -> Iterator[sqlite3.Connection]:
    """写事务上下文：正常退出提交，异常回滚并关闭连接。"""
    with closing(connect()) as db:
        with db:
            yield db


def ensure_schema(db: sqlite3.Connection) -> None:
    db.execute(
        "CREATE TABLE IF NOT EXISTS feedback ("
        "id INTEGER PRIMARY KEY, text TEXT NOT NULL, suggested TEXT, score REAL, "
        "example TEXT, reviewed TEXT)"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS review_decisions ("
        "decision_id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "item_id INTEGER NOT NULL, text TEXT NOT NULL, label TEXT NOT NULL, "
        "operator TEXT, machine_suggested TEXT, machine_score REAL, machine_example TEXT, "
        "created_at TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'active', "
        "revoke_credential TEXT, revoked_at TEXT, revoke_reason TEXT, revoke_operator TEXT)"
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_review_decisions_item "
        "ON review_decisions(item_id, decision_id)"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS revocation_credentials ("
        "credential TEXT PRIMARY KEY, decision_id INTEGER NOT NULL UNIQUE, "
        "item_id INTEGER NOT NULL, text TEXT NOT NULL, revoked_label TEXT NOT NULL, "
        "operator TEXT, reason TEXT, issued_at TEXT NOT NULL)"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS prediction_receipts ("
        "item_id INTEGER PRIMARY KEY, text TEXT NOT NULL, state TEXT NOT NULL, "
        "created_at TEXT NOT NULL, delivered_at TEXT, delivery_mode TEXT, "
        "frozen_result_json TEXT NOT NULL, evidence_json TEXT NOT NULL)"
    )


# ---------------------------------------------------------------------------
# 文本分类（保留原有 TF-IDF + 余弦算法，证据改为带来源的列表，同文多来源不再互相覆盖）
# ---------------------------------------------------------------------------

def tokenize(text: str) -> Counter:
    """中文按 bigram 切词，英文按单词切词。"""
    import re
    from collections import Counter

    chunks = re.findall(r"[㐀-鿿]+|[a-z0-9]+", text.lower())
    tokens: Counter = Counter()
    for chunk in chunks:
        if chunk.isascii() or len(chunk) == 1:
            tokens[chunk] += 1
        else:
            for i in range(len(chunk) - 1):
                tokens[chunk[i : i + 2]] += 1
    return tokens


def _vector(counts: Any, doc_count: int, frequency: dict[str, int]) -> dict[str, float]:
    from math import log

    return {
        term: (1 + log(n)) * (1 + log((1 + doc_count) / (1 + frequency[term])))
        for term, n in counts.items()
    }


def classify(text: str, evidence: list[dict[str, Any]]) -> dict[str, Any]:
    """对文本分类，返回最终建议、逐来源相似度与完整排名（回执依据）。"""
    from math import sqrt

    text = (text or "").strip()
    documents = [
        (source, tokenize(source["sample"]))
        for source in evidence
        if source.get("sample")
    ]
    from collections import Counter

    # 与历史分拣台分类器一致：frequency 是文档频率（每个文档中的每个词只计一次），
    # 不是跨文档词频求和。
    frequency: Counter = Counter()
    for _, doc in documents:
        frequency.update(doc.keys())
    doc_count = len(documents)

    query = _vector(tokenize(text), doc_count, frequency)
    query_norm = sqrt(sum(v * v for v in query.values()))

    matches: list[dict[str, Any]] = []
    label_best: dict[str, tuple[float, str]] = {}
    for source, doc_counts in documents:
        vec = _vector(doc_counts, doc_count, frequency)
        denom = query_norm * sqrt(sum(v * v for v in vec.values()))
        sim = sum(v * vec.get(term, 0) for term, v in query.items()) / denom if denom else 0.0
        match = {
            "source_id": source["source_id"],
            "source_name": source["source_name"],
            "kind": source["kind"],
            "label": source["label"],
            "sample": source["sample"],
            "item_id": source.get("item_id"),
            "decision_id": source.get("decision_id"),
            "status": source.get("status", DECISION_ACTIVE),
            "credential": source.get("credential"),
            "operator": source.get("operator"),
            "registered_at": source.get("registered_at"),
            "score": round(sim, 4),
        }
        matches.append(match)
        current = label_best.get(source["label"])
        if current is None or sim > current[0]:
            label_best[source["label"]] = (sim, source["sample"])

    ranked_labels = sorted(label_best, key=lambda lbl: label_best[lbl][0], reverse=True)
    if not ranked_labels:
        return {
            "suggested": None,
            "raw_best_label": None,
            "score": 0.0,
            "example": None,
            "certain": False,
            "runner_up": None,
            "runner_up_score": 0.0,
            "ranked": [],
            "matches": [],
        }

    best_label = ranked_labels[0]
    best_score, best_sample = label_best[best_label]
    runner_label = ranked_labels[1] if len(ranked_labels) > 1 else None
    runner_score = label_best[runner_label][0] if runner_label else 0.0
    certain = best_score >= MIN_CONFIDENCE and best_score - runner_score >= MARGIN

    matches.sort(key=lambda m: m["score"], reverse=True)
    return {
        # 门槛内才给确定主题；不确定时 suggested=None，与历史行为一致。
        "suggested": best_label if certain else None,
        "raw_best_label": best_label,
        "score": round(best_score, 4),
        "example": best_sample if best_score else None,
        "certain": certain,
        "runner_up": runner_label,
        "runner_up_score": round(runner_score, 4),
        "ranked": [
            {"label": label, "score": round(label_best[label][0], 4),
             "sample": label_best[label][1]}
            for label in ranked_labels
        ],
        "matches": matches,
    }


# ---------------------------------------------------------------------------
# 证据来源装载：内置样本 + 仍有效的人工复核决定（同文多条各自独立）
# ---------------------------------------------------------------------------

def builtin_evidence() -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for label, samples in SAMPLES.items():
        for sample in samples:
            out.append(
                {
                    "kind": "builtin",
                    "label": label,
                    "sample": sample,
                    "source_id": f"builtin:{label}:{sample}",
                    "source_name": f"内置样本 · {label}",
                    "item_id": None,
                    "decision_id": None,
                    "status": DECISION_ACTIVE,
                    "credential": None,
                    "operator": None,
                    "registered_at": None,
                }
            )
    return out


def load_evidence(db: sqlite3.Connection, *, include_revoked: bool = False) -> list[dict[str, Any]]:
    """装载分类证据。默认只含有效复核决定；include_revoked 用于回执还原当时快照。"""
    evidence = builtin_evidence()
    rows = db.execute(
        """
        SELECT d.decision_id, d.item_id, d.text, d.label, d.operator,
               d.created_at, d.status, d.revoke_credential
        FROM review_decisions d
        ORDER BY d.decision_id
        """
    ).fetchall()
    known_items: set[int] = set()
    for row in rows:
        known_items.add(row["item_id"])
        if row["status"] != DECISION_ACTIVE and not include_revoked:
            continue
        evidence.append(
            {
                "kind": "review",
                "label": row["label"],
                "sample": row["text"],
                "source_id": f"review:{row['item_id']}:{row['decision_id']}",
                "source_name": f"人工复核 #{row['item_id']}（决定 D{row['decision_id']}）",
                "item_id": row["item_id"],
                "decision_id": row["decision_id"],
                "status": row["status"],
                "credential": row["revoke_credential"],
                "operator": row["operator"],
                "registered_at": row["created_at"],
            }
        )

    # 兼容功能上线前已经存在的旧库：feedback.reviewed 有值但没有决定记录。
    legacy = db.execute(
        "SELECT id, text, reviewed FROM feedback WHERE reviewed IS NOT NULL ORDER BY id"
    ).fetchall()
    for row in legacy:
        if row["id"] in known_items:
            continue
        evidence.append(
            {
                "kind": "review",
                "label": row["reviewed"],
                "sample": row["text"],
                "source_id": f"review:{row['id']}:legacy",
                "source_name": f"人工复核 #{row['id']}（历史记录）",
                "item_id": row["id"],
                "decision_id": None,
                "status": DECISION_ACTIVE,
                "credential": None,
                "operator": None,
                "registered_at": None,
            }
        )
    return evidence


# ---------------------------------------------------------------------------
# 序列化与读取
# ---------------------------------------------------------------------------

def feedback_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "text": row["text"],
        "suggested": row["suggested"],
        "score": row["score"],
        "example": row["example"],
        "reviewed": row["reviewed"],
    }


def decision_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "decision_id": row["decision_id"],
        "item_id": row["item_id"],
        "text": row["text"],
        "label": row["label"],
        "operator": row["operator"],
        "machine_suggested": row["machine_suggested"],
        "machine_score": row["machine_score"],
        "machine_example": row["machine_example"],
        "created_at": row["created_at"],
        "status": row["status"],
        "revoke_credential": row["revoke_credential"],
        "revoked_at": row["revoked_at"],
        "revoke_reason": row["revoke_reason"],
        "revoke_operator": row["revoke_operator"],
    }


def credential_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "credential": row["credential"],
        "credential_no": row["credential"],
        "decision_id": row["decision_id"],
        "item_id": row["item_id"],
        "text": row["text"],
        "revoked_label": row["revoked_label"],
        "operator": row["operator"],
        "reason": row["reason"],
        "issued_at": row["issued_at"],
    }


def get_feedback(db: sqlite3.Connection, item_id: int) -> sqlite3.Row | None:
    return db.execute("SELECT * FROM feedback WHERE id=?", (item_id,)).fetchone()


def get_receipt_row(db: sqlite3.Connection, item_id: int) -> sqlite3.Row | None:
    return db.execute(
        "SELECT * FROM prediction_receipts WHERE item_id=?", (item_id,)
    ).fetchone()


def receipt_view(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "receipt_no": f"RCPT-{row['item_id']:04d}",
        "item_id": row["item_id"],
        "text": row["text"],
        "state": row["state"],
        "created_at": row["created_at"],
        "delivered_at": row["delivered_at"],
        "delivery_mode": row["delivery_mode"],
        "result": json.loads(row["frozen_result_json"]),
        "evidence": json.loads(row["evidence_json"]),
    }


def review_state(db: sqlite3.Connection, item: sqlite3.Row) -> dict[str, Any]:
    """推导一条反馈当前的复核状态。"""
    latest = db.execute(
        "SELECT * FROM review_decisions WHERE item_id=? ORDER BY decision_id DESC LIMIT 1",
        (item["id"],),
    ).fetchone()
    active = db.execute(
        "SELECT * FROM review_decisions WHERE item_id=? AND status=? "
        "ORDER BY decision_id DESC LIMIT 1",
        (item["id"], DECISION_ACTIVE),
    ).fetchone()
    credential = None
    if latest is not None and latest["status"] == DECISION_REVOKED:
        cred_row = db.execute(
            "SELECT * FROM revocation_credentials WHERE decision_id=?",
            (latest["decision_id"],),
        ).fetchone()
        credential = credential_dict(cred_row) if cred_row else latest["revoke_credential"]
    if active is not None:
        state = "confirmed"
    elif item["reviewed"]:
        state = "confirmed"  # 旧库遗留 reviewed
    elif latest is not None and latest["status"] == DECISION_REVOKED:
        state = "revoked"
    else:
        state = "pending"
    return {
        "review_state": state,
        "current_decision_id": active["decision_id"] if active else None,
        "latest_decision_id": latest["decision_id"] if latest else None,
        "current_credential": credential,
        "can_revoke": active is not None or bool(item["reviewed"] and latest is None),
    }


def diff_evidence(
    snapshot: list[dict[str, Any]],
    current: list[dict[str, Any]],
    all_sources: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """对比受理回执快照与当前有效来源，给出证据变动原因。

    快照冻结于受理当时（撤销凭据可能尚未签发），因此撤销来源的当前凭据
    从 ``all_sources``（含已撤销决定的完整装载）中补全。
    """
    current_by_id = {source["source_id"]: source for source in current}
    all_by_id = {source["source_id"]: source for source in (all_sources or [])}
    changes: list[dict[str, Any]] = []
    for source in snapshot:
        if source["kind"] != "review":
            continue
        now_source = current_by_id.get(source["source_id"])
        if now_source is None or now_source.get("status") == DECISION_REVOKED:
            latest = all_by_id.get(source["source_id"], {})
            credential = latest.get("credential") or source.get("credential")
            changes.append(
                {
                    "type": "evidence_revoked",
                    "source_id": source["source_id"],
                    "item_id": source.get("item_id"),
                    "decision_id": source.get("decision_id"),
                    "label": source["label"],
                    "sample": source["sample"],
                    "status": DECISION_REVOKED,
                    "credential": credential,
                    "message": (
                        f"取样时使用的人工复核来源 #{source.get('item_id')}"
                        f"（决定 D{source.get('decision_id')}，人工主题「{source['label']}」）"
                        f"已被撤销"
                        + (f"，撤销凭据 {credential}" if credential else "")
                        + "，重算不再采用该证据。"
                    ),
                }
            )
    snapshot_ids = {source["source_id"] for source in snapshot}
    for source in current:
        if source["kind"] == "review" and source["source_id"] not in snapshot_ids:
            changes.append(
                {
                    "type": "evidence_added",
                    "source_id": source["source_id"],
                    "item_id": source.get("item_id"),
                    "decision_id": source.get("decision_id"),
                    "label": source["label"],
                    "sample": source["sample"],
                    "credential": source.get("credential"),
                    "message": (
                        f"受理后新增有效人工复核来源 #{source.get('item_id')}"
                        f"（决定 D{source.get('decision_id')}，主题「{source['label']}」）。"
                    ),
                }
            )
    return changes


# ---------------------------------------------------------------------------
# 用例操作
# ---------------------------------------------------------------------------

def create_prediction(
    text: str,
    *,
    operator: str | None = None,
    accept_only: bool = False,
) -> dict[str, Any]:
    """登记一条预测；accept_only=True 时只受理并冻结取样回执，不交付最终建议。"""
    text = text.strip()
    if len(text) < 2:
        raise TriageDeskError("请至少输入两个字符", 422)
    with session() as db:
        cursor = db.execute(
            "INSERT INTO feedback(text, suggested, score, example, reviewed) "
            "VALUES (?,?,?,?,?)",
            (text, None, None, None, None),
        )
        item_id = int(cursor.lastrowid)
        evidence = load_evidence(db)
        result = classify(text, evidence)
        now = now_text()
        state = RECEIPT_ACCEPTED if accept_only else RECEIPT_DELIVERED
        if not accept_only:
            db.execute(
                "UPDATE feedback SET suggested=?, score=?, example=? WHERE id=?",
                (result["suggested"], result["score"], result["example"], item_id),
            )
        db.execute(
            "INSERT INTO prediction_receipts"
            "(item_id, text, state, created_at, delivered_at, delivery_mode, "
            "frozen_result_json, evidence_json) VALUES (?,?,?,?,?,?,?,?)",
            (
                item_id,
                text,
                state,
                now,
                now if state == RECEIPT_DELIVERED else None,
                "immediate" if state == RECEIPT_DELIVERED else None,
                json.dumps(result, ensure_ascii=False),
                json.dumps(evidence, ensure_ascii=False),
            ),
        )
        item = feedback_dict(get_feedback(db, item_id))
        receipt = receipt_view(get_receipt_row(db, item_id))
        state_info = review_state(db, get_feedback(db, item_id))
    return {
        **item,
        "status": state,
        "operator": operator,
        "receipt_no": receipt["receipt_no"],
        "receipt": receipt,
        "sources": result["matches"],
        **state_info,
    }


def list_recent(limit: int = 25) -> dict[str, Any]:
    with session() as db:
        rows = db.execute(
            "SELECT * FROM feedback ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        items: list[dict[str, Any]] = []
        for row in rows:
            item = feedback_dict(row)
            item.update(review_state(db, row))
            receipt = get_receipt_row(db, row["id"])
            item["has_receipt"] = receipt is not None
            item["receipt_state"] = receipt["state"] if receipt else None
            items.append(item)
    return {"labels": list(SAMPLES.keys()), "items": items}


def get_detail(item_id: int) -> dict[str, Any] | None:
    with session() as db:
        row = get_feedback(db, item_id)
        if row is None:
            return None
        item = feedback_dict(row)
        item.update(review_state(db, row))
        decisions = [
            decision_dict(r)
            for r in db.execute(
                "SELECT * FROM review_decisions WHERE item_id=? ORDER BY decision_id",
                (item_id,),
            ).fetchall()
        ]
        credentials = [
            credential_dict(r)
            for r in db.execute(
                "SELECT * FROM revocation_credentials WHERE item_id=? ORDER BY issued_at, credential",
                (item_id,),
            ).fetchall()
        ]
        receipt_row = get_receipt_row(db, item_id)
        receipt = receipt_view(receipt_row) if receipt_row else None

        recompute: dict[str, Any] | None = None
        if receipt is not None:
            current_evidence = load_evidence(db)
            all_evidence = load_evidence(db, include_revoked=True)
            current_result = classify(row["text"], current_evidence)
            changes = diff_evidence(
                receipt["evidence"], current_evidence, all_evidence
            )
            recompute = {
                "result": current_result,
                "changes": changes,
                "evidence_count": len(current_evidence),
            }
        return {
            "item": item,
            "decisions": decisions,
            "credentials": credentials,
            "receipt": receipt,
            "recompute": recompute,
        }


def confirm_review(item_id: int, label: str, operator: str | None = None) -> dict[str, Any]:
    """保存一次人工确认（复核决定）。撤销后可对同一编号再次确认，产生新决定。"""
    if label not in SAMPLES:
        raise TriageDeskError("未知主题", 422)
    with session() as db:
        row = get_feedback(db, item_id)
        if row is None:
            raise TriageDeskError("反馈不存在", 404)
        now = now_text()
        cursor = db.execute(
            """
            INSERT INTO review_decisions
            (item_id, text, label, operator, machine_suggested, machine_score,
             machine_example, created_at, status)
            VALUES (?,?,?,?,?,?,?,?,?)
            """,
            (
                item_id,
                row["text"],
                label,
                operator or "客服",
                row["suggested"],
                row["score"],
                row["example"],
                now,
                DECISION_ACTIVE,
            ),
        )
        decision_id = int(cursor.lastrowid)
        db.execute("UPDATE feedback SET reviewed=? WHERE id=?", (label, item_id))
        decision = decision_dict(
            db.execute(
                "SELECT * FROM review_decisions WHERE decision_id=?", (decision_id,)
            ).fetchone()
        )
    return {"id": item_id, "reviewed": label, "decision_id": decision_id,
            "created_at": now, "decision": decision}


def _issue_revocation(
    db: sqlite3.Connection,
    decision: sqlite3.Row,
    *,
    reason: str | None,
    operator: str | None,
) -> dict[str, Any]:
    """在事务内把一个决定置为撤销并登记唯一凭据。"""
    item_id = decision["item_id"]
    decision_id = decision["decision_id"]
    credential_code = f"RVK-{item_id:04d}-D{decision_id:06d}"
    now = now_text()
    reason_text = (reason or "").strip() or "客服点错主题，撤销该次人工确认"
    operator_text = (operator or "").strip() or "客服"
    db.execute(
        """
        UPDATE review_decisions
        SET status=?, revoke_credential=?, revoked_at=?, revoke_reason=?, revoke_operator=?
        WHERE decision_id=?
        """,
        (DECISION_REVOKED, credential_code, now, reason_text, operator_text, decision_id),
    )
    db.execute(
        """
        INSERT INTO revocation_credentials
        (credential, decision_id, item_id, text, revoked_label, operator, reason, issued_at)
        VALUES (?,?,?,?,?,?,?,?)
        """,
        (
            credential_code,
            decision_id,
            item_id,
            decision["text"],
            decision["label"],
            operator_text,
            reason_text,
            now,
        ),
    )
    # 只清除当前人工回显，原机器建议/命中样本原样保留。
    db.execute("UPDATE feedback SET reviewed=NULL WHERE id=?", (item_id,))
    cred_row = db.execute(
        "SELECT * FROM revocation_credentials WHERE credential=?", (credential_code,)
    ).fetchone()
    return credential_dict(cred_row)


def revoke_review(
    *,
    item_id: int | None = None,
    decision_id: int | None = None,
    reason: str | None = None,
    operator: str | None = None,
) -> dict[str, Any]:
    """撤销指定的一次复核决定，签发撤销凭据。

    幂等：同一决定重复撤销时原样返回已登记凭据，不新增记录。
    撤销范围严格限定在指定决定/编号，同文的其他来源（如 8 号）不受影响。
    """
    with session() as db:
        if decision_id is not None:
            decision = db.execute(
                "SELECT * FROM review_decisions WHERE decision_id=?", (decision_id,)
            ).fetchone()
            if decision is None:
                raise TriageDeskError(f"复核决定 D{decision_id} 不存在", 404)
            item_id = decision["item_id"]
        else:
            if item_id is None:
                raise TriageDeskError("缺少要撤销的复核编号", 422)
            row = get_feedback(db, item_id)
            if row is None:
                raise TriageDeskError(f"反馈 #{item_id} 不存在", 404)
            decision = db.execute(
                "SELECT * FROM review_decisions WHERE item_id=? ORDER BY decision_id DESC LIMIT 1",
                (item_id,),
            ).fetchone()
            if decision is None and row["reviewed"]:
                # 旧库遗留确认：补登一条决定再撤销，保证凭据与历史可追溯。
                now = now_text()
                cursor = db.execute(
                    """
                    INSERT INTO review_decisions
                    (item_id, text, label, operator, machine_suggested, machine_score,
                     machine_example, created_at, status)
                    VALUES (?,?,?,?,?,?,?,?,?)
                    """,
                    (item_id, row["text"], row["reviewed"], "历史记录",
                     row["suggested"], row["score"], row["example"], now, DECISION_ACTIVE),
                )
                decision = db.execute(
                    "SELECT * FROM review_decisions WHERE decision_id=?",
                    (int(cursor.lastrowid),),
                ).fetchone()

        if decision is None:
            raise TriageDeskError(f"反馈 #{item_id} 没有可撤销的人工确认", 409)

        duplicate = False
        credential: dict[str, Any] | None = None
        if decision["status"] == DECISION_REVOKED:
            cred_row = db.execute(
                "SELECT * FROM revocation_credentials WHERE decision_id=?",
                (decision["decision_id"],),
            ).fetchone()
            if cred_row is not None:
                credential = credential_dict(cred_row)
                duplicate = True
            else:
                # 数据不一致的兜底：补登记凭据。
                credential = _issue_revocation(
                    db, decision, reason=reason, operator=operator
                )
        else:
            credential = _issue_revocation(
                db, decision, reason=reason, operator=operator
            )

        refreshed_decision = decision_dict(
            db.execute(
                "SELECT * FROM review_decisions WHERE decision_id=?",
                (decision["decision_id"],),
            ).fetchone()
        )
        item = feedback_dict(get_feedback(db, item_id))
        state_info = review_state(db, get_feedback(db, item_id))

    if duplicate:
        message = (
            f"复核 #{item_id} 的该次确认已撤销，撤销凭据 {credential['credential']} "
            "原样返回，重复撤销只登记一次"
        )
    else:
        message = (
            f"复核 #{item_id}（人工主题「{refreshed_decision['label']}」）已撤销，"
            f"撤销凭据 {credential['credential']} 已签发，原反馈恢复为可再办状态"
        )
    return {
        "ok": True,
        "message": message,
        "duplicate": duplicate,
        "credential": credential,
        "credential_no": credential["credential"],
        "item_id": item_id,
        "item": item,
        "decision": refreshed_decision,
        **state_info,
    }


def list_revocations() -> dict[str, Any]:
    with session() as db:
        rows = db.execute(
            "SELECT * FROM revocation_credentials ORDER BY issued_at DESC, credential DESC"
        ).fetchall()
        items: list[dict[str, Any]] = []
        for row in rows:
            cred = credential_dict(row)
            item = get_feedback(db, row["item_id"])
            cred["item_text"] = item["text"] if item else row["text"]
            cred["item_reviewed_now"] = item["reviewed"] if item else None
            latest = db.execute(
                "SELECT status FROM review_decisions WHERE item_id=? "
                "ORDER BY decision_id DESC LIMIT 1",
                (row["item_id"],),
            ).fetchone()
            cred["item_state_now"] = latest["status"] if latest else None
            items.append(cred)
    return {"items": items, "total": len(items)}


def get_credential(credential_code: str) -> dict[str, Any] | None:
    with session() as db:
        row = db.execute(
            "SELECT * FROM revocation_credentials WHERE credential=?", (credential_code,)
        ).fetchone()
        if row is None:
            return None
        cred = credential_dict(row)
        detail = get_detail(row["item_id"])
        cred["detail"] = detail
        return cred


def recompute_item(item_id: int) -> dict[str, Any]:
    """用当前仍有效的来源重新计算（不落库，不覆盖旧预测回显）。"""
    detail = get_detail(item_id)
    if detail is None:
        raise TriageDeskError(f"反馈 #{item_id} 不存在", 404)
    if detail["receipt"] is None:
        # 没有回执的旧数据也允许直接重算。
        with session() as db:
            row = get_feedback(db, item_id)
            evidence = load_evidence(db)
            result = classify(row["text"], evidence)
        return {"item_id": item_id, "result": result, "changes": [],
                "receipt_basis": None}
    return {
        "item_id": item_id,
        "result": detail["recompute"]["result"],
        "changes": detail["recompute"]["changes"],
        "receipt_basis": detail["receipt"]["result"],
        "receipt_state": detail["receipt"]["state"],
    }


def deliver_prediction(item_id: int, mode: str = "recompute") -> dict[str, Any]:
    """交付受理中但未交付的预测。

    - mode='original'：按受理回执冻结的原取样继续，交付当时结果；
    - mode='recompute'（默认）：先核对证据变动，再用当前有效来源重算交付。
    已交付的预测重复调用时返回冻结结果，绝不被最新回显覆盖。
    """
    mode = mode if mode in ("original", "recompute") else "recompute"
    with session() as db:
        row = get_feedback(db, item_id)
        if row is None:
            raise TriageDeskError(f"反馈 #{item_id} 不存在", 404)
        receipt_row = get_receipt_row(db, item_id)
        if receipt_row is None:
            raise TriageDeskError(f"#{item_id} 没有预测取样回执", 409)
        receipt = receipt_view(receipt_row)

        if receipt["state"] == RECEIPT_DELIVERED:
            item = feedback_dict(row)
            return {
                "item_id": item_id,
                "already_delivered": True,
                "mode": receipt["delivery_mode"] or "immediate",
                "item": item,
                "result": receipt["result"],
                "receipt": receipt,
                "changes": [],
                "message": f"预测 #{item_id} 已交付，保留受理时的冻结建议，不随最新证据回刷",
            }

        frozen = receipt["result"]
        changes: list[dict[str, Any]] = []
        if mode == "original":
            result = frozen
            evidence = receipt["evidence"]
        else:
            evidence = load_evidence(db)
            all_evidence = load_evidence(db, include_revoked=True)
            result = classify(row["text"], evidence)
            changes = diff_evidence(
                receipt["evidence"], evidence, all_evidence
            )

        now = now_text()
        db.execute(
            "UPDATE feedback SET suggested=?, score=?, example=? WHERE id=?",
            (result["suggested"], result["score"], result["example"], item_id),
        )
        db.execute(
            "UPDATE prediction_receipts SET state=?, delivered_at=?, delivery_mode=? "
            "WHERE item_id=?",
            (RECEIPT_DELIVERED, now, mode, item_id),
        )
        item = feedback_dict(get_feedback(db, item_id))
        updated_receipt = receipt_view(get_receipt_row(db, item_id))

    message = (
        f"预测 #{item_id} 已按受理回执的原取样交付"
        if mode == "original"
        else f"预测 #{item_id} 已按当前有效来源重算交付，证据变动 {len(changes)} 项"
    )
    return {
        "item_id": item_id,
        "already_delivered": False,
        "mode": mode,
        "item": item,
        "result": result,
        "receipt": updated_receipt,
        "changes": changes,
        "message": message,
    }
