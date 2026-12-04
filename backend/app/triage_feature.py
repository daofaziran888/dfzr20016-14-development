"""Local TF-IDF nearest-example classifier with abstention and reviewed examples.

分拣台首页（/desk）的接口层：预测、近期反馈、人工确认，以及本次新增的
撤销复核凭据、取样回执核对与证据重算。领域与持久化逻辑在 ``app.triage_desk``。

Plus feature endpoints exposing cross-module business logic.
"""

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from app import triage_desk as desk

router = APIRouter(prefix="/api/triage", tags=["反馈分拣"])

# 兼容历史导入：SAMPLES / _tokens 仍可从本模块取得。
SAMPLES = desk.SAMPLES
_tokens = desk.tokenize


def _connect():
    """历史接口：打开分拣台 sqlite 连接（新表结构由领域层自动迁移）。"""
    return desk.connect()


def _classify(text: str, examples):
    """历史接口：examples 为 ``[(label, sample), ...]``，返回 ``(主题或None, 分数, 命中样本)``。

    新代码请直接使用 ``app.triage_desk.classify``（带来源回执）。
    """
    evidence = [
        {
            "kind": "legacy",
            "label": label,
            "sample": sample,
            "source_id": f"legacy:{label}:{sample}",
            "source_name": str(label),
            "item_id": None,
            "decision_id": None,
            "status": desk.DECISION_ACTIVE,
            "credential": None,
            "operator": None,
            "registered_at": None,
        }
        for label, sample in examples
    ]
    result = desk.classify(text, evidence)
    return result["suggested"], result["score"], result["example"]


class Input(BaseModel):
    text: str = Field(min_length=2, max_length=1500, pattern=r"\S")
    operator: str | None = None
    # 受理但不交付：只冻结取样回执，供“撤销前已受理、尚未交付”的预测核对。
    accept_only: bool = False


class Review(BaseModel):
    label: str
    operator: str | None = None


class RevokeRequest(BaseModel):
    item_id: int | None = None
    id: int | None = None
    decision_id: int | None = None
    reason: str | None = None
    operator: str | None = None


class DeliverRequest(BaseModel):
    mode: str = "recompute"  # original = 按原回执继续；recompute = 按当前证据重算
    operator: str | None = None


def _desk_error(exc: desk.TriageDeskError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=str(exc))


@router.post("/predict")
def predict(item: Input):
    """预测一条反馈并当场交付；返回体在历史字段之外附带取样回执与来源明细。"""
    try:
        return desk.create_prediction(
            item.text, operator=item.operator, accept_only=item.accept_only
        )
    except desk.TriageDeskError as exc:
        raise _desk_error(exc)


@router.post("/predictions/accept")
def accept_prediction(item: Input):
    """只受理预测并冻结当时的取样回执，最终建议稍后通过 /{id}/deliver 交付。"""
    try:
        return desk.create_prediction(
            item.text, operator=item.operator, accept_only=True
        )
    except desk.TriageDeskError as exc:
        raise _desk_error(exc)


@router.get("/recent")
def recent():
    """近期反馈列表（含当前复核状态、撤销凭据与回执标记）。"""
    return desk.list_recent()


@router.get("/revocations")
def list_revocations():
    """全部撤销复核凭据（重复撤销不会产生第二条）。"""
    return desk.list_revocations()


@router.get("/revocations/{credential}")
def get_revocation(credential: str):
    """按凭据编号核对撤销记录及其关联反馈/决定/回执。"""
    result = desk.get_credential(credential)
    if result is None:
        raise HTTPException(status_code=404, detail="撤销凭据不存在")
    return result


@router.get("/items/{item_id}")
def get_item_alias(item_id: int):
    return get_item(item_id)


@router.get("/{item_id}")
def get_item(item_id: int):
    """打开一条反馈/复核：原机器建议、全部复核决定、撤销凭据、取样回执与当前重算。"""
    detail = desk.get_detail(item_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="反馈不存在")
    return detail


@router.get("/{item_id}/receipt")
def get_receipt(item_id: int):
    detail = desk.get_detail(item_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="反馈不存在")
    if detail["receipt"] is None:
        raise HTTPException(status_code=404, detail="该预测没有取样回执")
    return detail["receipt"]


@router.post("/{item_id}/review")
def review(item_id: int, item: Review):
    """保存一次人工确认的主题（复核决定）。撤销后可对同一编号重新确认。"""
    try:
        return desk.confirm_review(item_id, item.label, operator=item.operator)
    except desk.TriageDeskError as exc:
        raise _desk_error(exc)


@router.post("/revoke")
def revoke_by_body(payload: RevokeRequest):
    """统一撤销入口：可按反馈编号（item_id/id）或复核决定编号（decision_id）撤销。"""
    item_id = payload.item_id if payload.item_id is not None else payload.id
    try:
        return desk.revoke_review(
            item_id=item_id,
            decision_id=payload.decision_id,
            reason=payload.reason,
            operator=payload.operator,
        )
    except desk.TriageDeskError as exc:
        raise _desk_error(exc)


@router.post("/{item_id}/revoke")
def revoke_item(item_id: int, payload: RevokeRequest | None = None):
    """撤销指定反馈编号上当前的人工确认，签发撤销复核凭据（幂等）。"""
    payload = payload or RevokeRequest()
    try:
        return desk.revoke_review(
            item_id=item_id,
            decision_id=payload.decision_id,
            reason=payload.reason,
            operator=payload.operator,
        )
    except desk.TriageDeskError as exc:
        raise _desk_error(exc)


@router.post("/reviews/{decision_id}/revoke")
def revoke_decision(decision_id: int, payload: RevokeRequest | None = None):
    """按复核决定编号撤销某一次确认，作用范围仅限该决定。"""
    payload = payload or RevokeRequest()
    try:
        return desk.revoke_review(
            decision_id=decision_id,
            reason=payload.reason,
            operator=payload.operator,
        )
    except desk.TriageDeskError as exc:
        raise _desk_error(exc)


@router.post("/{item_id}/recompute")
def recompute(item_id: int):
    """用当前仍有效的来源重新判断，返回新结果与证据变动原因；不覆盖旧预测回显。"""
    try:
        return desk.recompute_item(item_id)
    except desk.TriageDeskError as exc:
        raise _desk_error(exc)


@router.post("/{item_id}/deliver")
def deliver(item_id: int, payload: DeliverRequest | None = None):
    """交付受理中未交付的预测：按原回执继续，或先说明证据撤销再重算交付。"""
    payload = payload or DeliverRequest()
    try:
        return desk.deliver_prediction(item_id, mode=payload.mode)
    except desk.TriageDeskError as exc:
        raise _desk_error(exc)


# ---- Feature endpoints exposing cross-module business logic ----

router_feature = APIRouter(prefix="/api/feature", tags=["分拣台特性"])


class InquiryWithPredict(BaseModel):
    用户编号: str
    咨询内容: str
    咨询渠道: str
    负责人: str = "系统"


@router_feature.post("/inquiry-with-predict")
def inquiry_with_predict(item: InquiryWithPredict):
    """一站式登记咨询并自动触发意图预测。"""
    from app.services.inquiry import InquiryService
    svc = InquiryService()
    values = {
        "用户编号": item.用户编号,
        "咨询内容": item.咨询内容,
        "咨询渠道": item.咨询渠道,
        "负责人": item.负责人,
        "登记时间": "",
        "登记编号": "",
        "生效版本": "v1.0",
        "备注说明": "",
    }
    entry, missing = svc.create_entry(values)
    if missing:
        raise HTTPException(422, f"缺少字段: {', '.join(missing)}")

    # 获取刚刚自动生成的预测结果
    from app.store import store
    predictions = [r for r in store.rows("intent_predict") if r.get("原始咨询") == item.咨询内容]
    return {
        "inquiry": entry,
        "prediction": predictions[-1] if predictions else None,
    }


@router_feature.get("/model-stats")
def get_model_stats():
    """获取当前模型统计指标。"""
    from app.services.model_stats import ModelStatsService
    svc = ModelStatsService()
    return svc.compute_current_stats()


@router_feature.get("/quality-report")
def quality_report():
    """获取质检统计数据。"""
    from app.services.quality import QualityService
    svc = QualityService()
    return svc.get_quality_stats()


@router_feature.get("/sla-status")
def sla_status():
    """获取SLA超时统计。"""
    from app.services.sla import SlaService
    svc = SlaService()
    return svc.get_overtime_stats()


@router_feature.get("/routing-table")
def routing_table():
    """获取当前路由规则映射表。"""
    from app.services.routing import RoutingService
    svc = RoutingService()
    return svc.get_routing_table()


@router_feature.get("/thresholds")
def get_thresholds():
    """获取当前有效阈值配置。"""
    from app.services.threshold import ThresholdService
    svc = ThresholdService()
    return svc.get_all_thresholds()


@router_feature.get("/escalation-check")
def escalation_check():
    """检查SLA超时情况并返回待升级列表。"""
    from app.services.escalation import EscalationService
    svc = EscalationService()
    return svc.check_sla_and_escalate()


@router_feature.get("/label-distribution")
def label_distribution():
    """获取标注数据类别分布。"""
    from app.services.label_tool import LabelToolService
    svc = LabelToolService()
    return svc.get_label_distribution()


@router_feature.get("/feedback-stats")
def feedback_stats():
    """获取用户反馈统计。"""
    from app.services.feedback import FeedbackService
    svc = FeedbackService()
    return svc.get_feedback_stats()


@router_feature.get("/agent-workload")
def agent_workload():
    """获取坐席工作负载统计。"""
    from app.services.agent import AgentService
    svc = AgentService()
    return svc.get_agent_workload()
