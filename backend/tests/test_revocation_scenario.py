"""撤销复核凭据端到端场景测试。

按任务叙述构造固定编号场景（独立临时 TRIAGE_DB）：

- 1~7 号：铺垫预测；
- 8 号：更早登记的同文反馈，人工确认「账户登录」（独立有效来源 D8）；
- 9~11 号：铺垫预测；
- 12 号：同文预测被客服误确认「账户安全」（决定 D12，后撤销，签发凭据）；
- 13 号：撤销受理前已受理但未交付的预测，回执冻结了当时读到的账户安全样本/来源；
- 14 号：撤销完成后才受理的预测，只能关联仍有效来源，重启后亦然；
- 客服凭凭据回到 12 号重新确认。

覆盖不变量：
1. 撤销只作用于指定复核决定，原机器建议与命中例子保留；
2. 同文的 8 号确认是独立来源，不受 12 号撤销影响；
3. 重复撤销幂等，凭据只登记一次；
4. 旧预测回执保留当时所用人工主题，重算/查看不刷写冻结回显；
5. 撤销前受理未交付的 13 号可按回执核对原取样，也能得到证据撤销说明与重算；
6. 撤销后受理的 14 号不含已撤销证据，新连接（模拟重启）同样排除；
7. 撤销后可对 12 号重新确认，产生新的复核决定。
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]

SAME_TEXT = "登录时短信验证码被拦截，换了手机号也收不到登录验证码"


@pytest.fixture()
def client(monkeypatch):
    """每个测试使用全新的临时分拣台库与工作台库，并重新导入 app。"""
    tmp = tempfile.mkdtemp(prefix="desk-revoke-")
    triage_db = os.path.join(tmp, "triage.sqlite3")
    workbench_db = os.path.join(tmp, "workbench.sqlite3")
    monkeypatch.setenv("TRIAGE_DB", triage_db)
    monkeypatch.setenv("WORKBENCH_DB", workbench_db)
    for mod in [k for k in list(sys.modules) if k == "app" or k.startswith("app.")]:
        del sys.modules[mod]
    from fastapi.testclient import TestClient
    from app.main import app

    with TestClient(app) as test_client:
        yield test_client, triage_db
    for path in (triage_db, workbench_db):
        try:
            os.unlink(path)
        except OSError:
            pass


def _predict(client, text, **extra):
    payload = {"text": text, **extra}
    response = client.post("/api/triage/predict", json=payload)
    assert response.status_code == 200, response.text
    return response.json()


def _accept(client, text):
    response = client.post("/api/triage/predictions/accept", json={"text": text})
    assert response.status_code == 200, response.text
    return response.json()


def _review(client, item_id, label, operator="客服"):
    response = client.post(
        f"/api/triage/{item_id}/review", json={"label": label, "operator": operator}
    )
    assert response.status_code == 200, response.text
    return response.json()


def _revoke(client, item_id, reason=None):
    body = {} if reason is None else {"reason": reason, "operator": "客服点错"}
    response = client.post(f"/api/triage/{item_id}/revoke", json=body)
    assert response.status_code == 200, response.text
    return response.json()


def _build_scenario(client):
    """构造 1..14 编号的叙述场景，返回各关键编号的响应。"""
    # 1~7 号铺垫
    fillers = [
        "视频播放卡顿没有声音",
        "搜索关键词没有结果怎么办",
        "支付完成订单仍显示未付款",
        "播放器一直缓冲无法拖动进度",
        "申请退款后一直处理中",
        "找回密码后账号无法登录",
        "搜索结果翻页重复出现",
    ]
    for text in fillers:
        _predict(client, text)
    # /recent 按 id 倒序返回，最新一条是 7 号
    assert client.get("/api/triage/recent").json()["items"][0]["id"] == 7

    # 8 号：更早的同文反馈，独立确认「账户登录」
    pred8 = _predict(client, SAME_TEXT)
    assert pred8["id"] == 8
    review8 = _review(client, 8, "账户登录", operator="客服甲")
    assert review8["decision_id"] == 1

    # 9~11 号铺垫
    for text in [
        "调整播放速度后字幕不同步",
        "信用卡扣款但交易失败",
        "筛选日期后找不到文章",
    ]:
        _predict(client, text)

    # 12 号：同文反馈，客服误点成「账户安全」
    pred12 = _predict(client, SAME_TEXT)
    assert pred12["id"] == 12
    machine12 = {
        "suggested": pred12["suggested"],
        "score": pred12["score"],
        "example": pred12["example"],
    }
    review12 = _review(client, 12, "账户安全", operator="客服乙")
    assert review12["decision_id"] == 2

    # 13 号：撤销受理前已受理、尚未交付；此刻已读到账户安全样本
    accepted13 = _accept(client, SAME_TEXT)
    assert accepted13["id"] == 13
    assert accepted13["status"] == "accepted"
    assert accepted13["suggested"] is None  # 尚未交付最终建议

    return {
        "pred8": pred8,
        "review8": review8,
        "pred12": pred12,
        "machine12": machine12,
        "review12": review12,
        "accepted13": accepted13,
    }


class TestRevocationCredentialScenario:
    def test_full_narrative_invariants(self, client):
        c, triage_db = client
        scene = _build_scenario(c)
        accepted13 = scene["accepted13"]

        # --- 13 号受理回执：冻结了当时实际使用的两份同文证据与账户安全样本 ---
        snapshot_sources = accepted13["receipt"]["evidence"]
        review_sources = [s for s in snapshot_sources if s["kind"] == "review"]
        by_item = {s["item_id"]: s for s in review_sources}
        assert set(by_item) >= {8, 12}
        assert by_item[8]["label"] == "账户登录"
        assert by_item[8]["status"] == "active"
        assert by_item[12]["label"] == "账户安全"
        assert by_item[12]["decision_id"] == 2
        assert by_item[12]["status"] == "active"  # 受理时撤销尚未发生
        security_samples = [
            s for s in snapshot_sources
            if s["kind"] == "builtin" and s["label"] == "账户安全"
        ]
        assert any("验证码" in s["sample"] for s in security_samples)
        # 同文证据对原文的相似度为满分，回执可查到当时所用人工主题
        frozen_matches = accepted13["receipt"]["result"]["matches"]
        d12_match = next(
            m for m in frozen_matches if m["source_id"] == "review:12:2"
        )
        assert d12_match["label"] == "账户安全"
        assert d12_match["score"] == 1.0
        frozen_result_copy = accepted13["receipt"]["result"]

        # --- 撤销 12 号复核：签发凭据、恢复可再办、保留机器建议与命中例子 ---
        revoke = _revoke(c, 12, reason="客服点错主题，应为账户登录")
        assert revoke["ok"] is True
        credential = revoke["credential"]
        assert credential["credential"].startswith("RVK-0012-")
        assert credential["item_id"] == 12
        assert credential["revoked_label"] == "账户安全"
        assert credential["reason"].startswith("客服点错主题")
        assert revoke["duplicate"] is False

        item12 = revoke["item"]
        assert item12["id"] == 12
        assert item12["reviewed"] is None  # 原反馈回到可再办
        assert item12["suggested"] == scene["machine12"]["suggested"]
        assert item12["score"] == scene["machine12"]["score"]
        assert item12["example"] == scene["machine12"]["example"]
        assert revoke["review_state"] == "revoked"

        # --- 重复撤销只记一次，返回同一凭据 ---
        revoke_again = _revoke(c, 12)
        assert revoke_again["duplicate"] is True
        assert revoke_again["credential"]["credential"] == credential["credential"]
        creds = c.get("/api/triage/revocations").json()
        assert creds["total"] == 1
        assert creds["items"][0]["credential"] == credential["credential"]

        # 凭据可按编号核对（响应内嵌该反馈的完整复核详情）
        cred_detail = c.get(f"/api/triage/revocations/{credential['credential']}")
        assert cred_detail.status_code == 200
        cred_body = cred_detail.json()
        assert cred_body["credential"] == credential["credential"]
        assert cred_body["detail"]["item"]["id"] == 12

        # --- 8 号同文确认是独立来源，主题仍然存在 ---
        detail8 = c.get("/api/triage/8").json()
        assert detail8["item"]["reviewed"] == "账户登录"
        assert detail8["item"]["review_state"] == "confirmed"
        assert detail8["item"]["current_decision_id"] == 1
        assert detail8["credentials"] == []
        evidence_now = c.get("/api/triage/8").json()["recompute"]
        assert any(
            m["source_id"] == "review:8:1" and m["label"] == "账户登录"
            for m in evidence_now["result"]["matches"]
        )

        # --- 打开 13 号复核：旧回执不被刷写，重算给出撤销说明与新结果 ---
        detail13 = c.get("/api/triage/13").json()
        assert detail13["receipt"]["state"] == "accepted"
        # 冻结回执与受理时完全一致（当时所用人工主题可查）
        assert detail13["receipt"]["result"] == frozen_result_copy
        # 重算证据中已没有 D12，仍有 8 号
        recompute = detail13["recompute"]
        assert not any(
            m["source_id"] == "review:12:2" for m in recompute["result"]["matches"]
        )
        assert any(
            m["source_id"] == "review:8:1" for m in recompute["result"]["matches"]
        )
        revoked_changes = [
            ch for ch in recompute["changes"] if ch["type"] == "evidence_revoked"
        ]
        assert len(revoked_changes) == 1
        change = revoked_changes[0]
        assert change["item_id"] == 12 and change["decision_id"] == 2
        assert change["label"] == "账户安全"
        assert change["credential"] == credential["credential"]
        assert "撤销" in change["message"]

        # 显式重算接口同样返回原因，且不落库覆盖
        recompute_resp = c.post("/api/triage/13/recompute")
        assert recompute_resp.status_code == 200
        rc = recompute_resp.json()
        assert any(ch["type"] == "evidence_revoked" for ch in rc["changes"])
        assert rc["receipt_basis"]["matches"] == frozen_result_copy["matches"]

        # 13 号可按回执用原取样交付（冻结结果，含当时的 D12 主题）
        deliver_orig = c.post("/api/triage/13/deliver", json={"mode": "original"})
        assert deliver_orig.status_code == 200
        do = deliver_orig.json()
        assert do["mode"] == "original"
        assert do["result"] == frozen_result_copy
        assert do["item"]["example"] == frozen_result_copy["example"]
        detail13_after = c.get("/api/triage/13").json()
        assert detail13_after["receipt"]["state"] == "delivered"
        assert detail13_after["receipt"]["result"] == frozen_result_copy

        # 已交付预测再次交付不会被最新回显覆盖
        redeliver = c.post("/api/triage/13/deliver", json={"mode": "recompute"})
        assert redeliver.json()["already_delivered"] is True
        assert redeliver.json()["result"] == frozen_result_copy

        # --- 撤销完成后才受理的 14 号：只关联仍有效来源 ---
        pred14 = _predict(c, SAME_TEXT)
        assert pred14["id"] == 14
        sources14 = pred14["receipt"]["evidence"]
        review14 = [s for s in sources14 if s["kind"] == "review"]
        assert {s["item_id"] for s in review14} == {8}
        assert not any(s["item_id"] == 12 for s in sources14)
        assert all(s["status"] == "active" for s in review14)
        assert all(not s.get("credential") for s in review14)
        assert not any(
            m["source_id"] == "review:12:2" for m in pred14["sources"]
        )

        # --- 重启模拟：新进程/新连接读同一库，撤销记录不会被重新采用 ---
        probe_code = (
            "import os, sys; sys.path.insert(0, {backend!r});"
            "os.environ['TRIAGE_DB']={db!r};"
            "from app.triage_desk import connect, load_evidence;"
            "db=connect(); ev=load_evidence(db);"
            "print('REVIEW_SOURCES=' + ','.join(s['source_id'] for s in ev if s['kind']=='review'));"
            "print('D12_STATUS=' + str(db.execute(\"SELECT status FROM review_decisions WHERE decision_id=2\").fetchone()[0]));"
            "print('CRED_COUNT=' + str(db.execute('SELECT COUNT(*) FROM revocation_credentials').fetchone()[0]))"
        ).format(backend=str(BACKEND_DIR), db=triage_db)
        probe = subprocess.run(
            [sys.executable, "-c", probe_code],
            capture_output=True,
            text=True,
            cwd=str(BACKEND_DIR),
        )
        assert probe.returncode == 0, probe.stderr
        assert "review:8:1" in probe.stdout
        assert "review:12:2" not in probe.stdout
        assert "D12_STATUS=revoked" in probe.stdout
        assert "CRED_COUNT=1" in probe.stdout

        # --- 客服凭凭据返回 12 号重新确认（新决定，旧凭据保留） ---
        reconfirm = _review(c, 12, "账户登录", operator="客服丙")
        assert reconfirm["decision_id"] == 3
        detail12_final = c.get("/api/triage/12").json()
        assert detail12_final["item"]["reviewed"] == "账户登录"
        assert detail12_final["item"]["review_state"] == "confirmed"
        assert detail12_final["item"]["current_decision_id"] == 3
        statuses = [(d["decision_id"], d["label"], d["status"]) for d in detail12_final["decisions"]]
        assert (2, "账户安全", "revoked") in statuses
        assert (3, "账户登录", "active") in statuses
        assert len(detail12_final["credentials"]) == 1

        # 新决定可再次撤销并签发新凭据，与旧凭据互不覆盖
        revoke_new = _revoke(c, 12, reason="重新确认后仍需撤销")
        assert revoke_new["credential"]["credential"].endswith("D000003")
        assert c.get("/api/triage/revocations").json()["total"] == 2
        # 8 号主题始终未消失
        assert c.get("/api/triage/8").json()["item"]["reviewed"] == "账户登录"


class TestRevocationApiGuardsAndCompat:
    def test_unknown_label_and_missing_items(self, client):
        c, _ = client
        r = c.post("/api/triage/1/review", json={"label": "不存在的主题"})
        assert r.status_code == 422
        assert c.post("/api/triage/999/revoke", json={}).status_code == 404
        assert c.get("/api/triage/999").status_code == 404
        assert c.get("/api/triage/revocations/NOPE").status_code == 404

    def test_legacy_response_shape_preserved(self, client):
        c, _ = client
        created = c.post("/api/triage/predict", json={"text": "视频播放卡顿怎么办"})
        assert created.status_code == 200
        body = created.json()
        for key in ("id", "text", "suggested", "score", "example", "reviewed"):
            assert key in body
        item_id = body["id"]
        reviewed = c.post(f"/api/triage/{item_id}/review", json={"label": "播放体验"})
        assert reviewed.status_code == 200
        reviewed_body = reviewed.json()
        assert reviewed_body["id"] == item_id
        assert reviewed_body["reviewed"] == "播放体验"
        assert reviewed_body["decision_id"] >= 1
        recent = c.get("/api/triage/recent").json()
        assert "labels" in recent and "items" in recent
        first = recent["items"][0]
        for key in ("id", "text", "suggested", "score", "example", "reviewed"):
            assert key in first

    def test_revoke_by_decision_id_and_body_alias(self, client):
        c, _ = client
        pred = c.post("/api/triage/predict", json={"text": "账户登录收不到验证码"}).json()
        rev = c.post(f"/api/triage/{pred['id']}/review", json={"label": "账户登录"}).json()
        # 按决定编号撤销
        r = c.post(f"/api/triage/reviews/{rev['decision_id']}/revoke", json={"reason": "x"})
        assert r.status_code == 200 and r.json()["duplicate"] is False
        # 统一 /revoke 入口按 id 幂等返回
        r2 = c.post("/api/triage/revoke", json={"id": pred["id"]})
        assert r2.status_code == 200 and r2.json()["duplicate"] is True


class TestDeskHomepageEntry:
    """分拣台首页静态资源必须提供撤销入口与凭据展示挂载点。"""

    def test_desk_assets_include_revoke_entry(self):
        desk_dir = BACKEND_DIR.parent / "frontend" / "public" / "desk"
        html = (desk_dir / "index.html").read_text(encoding="utf-8")
        main_js = (desk_dir / "main.js").read_text(encoding="utf-8")
        assert "revoke" in main_js
        assert "/revoke" in main_js
        assert "credential" in main_js
        assert "撤销" in html
        # 首页要有撤销凭据列表区域与详情回执/重算挂载点
        assert 'id="credentials"' in html
        assert 'id="receipt"' in html
        assert 'id="recompute"' in html
