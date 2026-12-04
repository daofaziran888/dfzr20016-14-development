import { $, api, list, action, notify } from "./client.js";

let selected = null;
let labels = [];

function p(className, text) {
  const el = document.createElement("p");
  if (className) el.className = className;
  if (text !== undefined) el.textContent = text;
  return el;
}

function button(text, className, testid) {
  const el = document.createElement("button");
  el.type = "button";
  el.textContent = text;
  if (className) el.className = className;
  if (testid) el.dataset.testid = testid;
  return el;
}

function scoreText(score) {
  const value = Number(score);
  return Number.isFinite(value) ? `样本相似度 ${Math.round(value * 100)}%` : "";
}

function ensureLabelOptions() {
  if (!$("label").options.length) {
    $("label").replaceChildren(
      new Option("请选择主题", ""),
      ...labels.map((t) => new Option(t, t)),
    );
  }
}

// ---- 取样回执：逐条来源展示实际用了什么 ----
function renderReceipt(receipt) {
  const box = $("receipt");
  box.replaceChildren();
  if (!receipt) {
    box.append(p("hint", "该反馈没有取样回执（功能上线前的旧记录），仍可直接核对原机器建议与命中样本。"));
    return;
  }
  box.append(
    p(
      "hint",
      `回执 ${receipt.receipt_no} · ${
        receipt.state === "accepted" ? "已受理、最终建议未交付" : "已交付"
      } · 冻结时间 ${receipt.created_at || "—"}`,
    ),
  );

  const ul = document.createElement("ul");
  ul.className = "source-list";
  for (const m of receipt.result?.matches || []) {
    const li = document.createElement("li");
    li.className = `source-row ${m.kind === "review" ? "review" : "builtin"}${
      m.status === "revoked" ? " is-revoked" : ""
    }`;
    const tag = document.createElement("span");
    tag.className = `tag ${m.kind === "review" ? "tag-review" : "tag-builtin"}`;
    tag.textContent =
      m.kind === "builtin"
        ? "内置样本"
        : `人工复核 #${m.item_id} · D${m.decision_id ?? "?"}`;
    const body = document.createElement("span");
    body.className = "source-body";
    body.textContent = `主题「${m.label}」｜样本：${m.sample}｜${Math.round(
      Number(m.score || 0) * 100,
    )}%`;
    li.append(tag, body);
    if (m.status === "revoked") {
      const revoked = document.createElement("span");
      revoked.className = "tag tag-revoked";
      revoked.textContent = `已撤销${m.credential ? ` ${m.credential}` : ""}`;
      li.append(revoked);
    }
    ul.append(li);
  }
  box.append(ul);

  const usedTopics = [
    ...new Set(
      (receipt.result?.matches || [])
        .filter((m) => m.kind === "review")
        .map((m) => `#${m.item_id} 确认「${m.label}」`),
    ),
  ];
  if (usedTopics.length) {
    box.append(
      p(
        "hint",
        `当时实际使用的人工主题：${usedTopics.join("、")}。本回执为受理时冻结内容，之后的撤销或重算不会刷写旧预测回显。`,
      ),
    );
  }
}

// ---- 重算结果 + 证据变动原因 ----
function renderRecompute(payload) {
  const box = $("recompute");
  box.replaceChildren();
  if (!payload || !payload.result) {
    box.append(p("hint", "打开本条复核时会自动按当前有效来源核对；也可点击「重新计算」。"));
    return;
  }
  const r = payload.result;
  const headline = document.createElement("p");
  headline.className = "recompute-head";
  const label = r.suggested || (r.raw_best_label ? `${r.raw_best_label}（低置信度，待人工复核）` : "证据不足，待人工复核");
  headline.textContent = `当前判断：${label} · ${scoreText(r.score)}`;
  box.append(headline);
  if (r.example) box.append(p("hint", `当前最相近样本：${r.example}`));

  const changes = payload.changes || [];
  if (changes.length) {
    const ul = document.createElement("ul");
    ul.className = "change-list";
    for (const change of changes) {
      const li = document.createElement("li");
      li.className = `change change-${change.type || "info"}`;
      li.textContent = change.message || JSON.stringify(change);
      ul.append(li);
    }
    box.append(ul);
  } else {
    box.append(p("hint", "与受理回执相比，当前有效来源没有变动，原取样依据仍然成立。"));
  }

  const top = (r.matches || []).slice(0, 5);
  if (top.length) {
    const ul = document.createElement("ul");
    ul.className = "source-list compact";
    for (const m of top) {
      const li = document.createElement("li");
      li.className = "source-row";
      li.textContent = `[${m.kind === "builtin" ? "内置" : `复核#${m.item_id}`}] 「${m.label}」 ${m.sample} — ${Math.round(
        Number(m.score || 0) * 100,
      )}%${m.status === "revoked" ? "（已撤销，不计入当前）" : ""}`;
      ul.append(li);
    }
    box.append(ul);
  }
}

function renderCredentialBox(credential, itemId) {
  const box = $("credential-box");
  if (!credential) {
    box.hidden = true;
    box.replaceChildren();
    return;
  }
  box.hidden = false;
  box.replaceChildren();
  const title = p("credential-title", `撤销复核凭据：${credential.credential}`);
  const meta = p(
    "hint",
    `撤销编号 #${credential.item_id ?? itemId} 的「${credential.revoked_label}」确认 · 签发于 ${credential.issued_at || "—"}${
      credential.reason ? ` · 原因：${credential.reason}` : ""
    }`,
  );
  const back = button(
    `返回 #${credential.item_id ?? itemId} 重新确认`,
    "secondary",
    `credential-return-${credential.item_id ?? itemId}`,
  );
  back.addEventListener("click", () => focusReview());
  box.append(title, meta, back);
}

function focusReview() {
  $("review").scrollIntoView({ behavior: "smooth", block: "center" });
  $("label").focus();
}

// ---- 打开某条反馈的复核详情（回执 / 状态 / 重算） ----
async function openItem(id) {
  selected = Number(id);
  const detail = await api(`/api/triage/${selected}`);
  const item = detail.item;
  ensureLabelOptions();
  $("result").hidden = false;
  $("result-id").textContent = `#${item.id}`;

  const machineLabel = item.suggested || detail.receipt?.result?.raw_best_label || "";
  const confidence = item.score != null ? Math.round(Number(item.score) * 100) : null;
  $("prediction").textContent =
    `${machineLabel || "证据不足，待人工复核"}` +
    (confidence != null ? ` · 样本相似度 ${confidence}%` : "");
  const hitExample = item.example || detail.receipt?.result?.example;
  $("example").textContent = hitExample
    ? `原机器命中样本：${hitExample}（撤销人工确认不会删除它）`
    : "没有相同的文本特征";

  const stateLine = $("review-state");
  stateLine.replaceChildren();
  const openRevoke = $("open-revoke");
  const revokePanel = $("revoke-panel");
  revokePanel.hidden = true;
  $("revoke-reason").value = "";

  if (item.review_state === "confirmed" && item.reviewed) {
    stateLine.className = "review-state state-confirmed";
    stateLine.textContent = `当前人工确认主题：「${item.reviewed}」（复核决定 D${item.current_decision_id ?? "?"}）`;
    openRevoke.hidden = false;
    $("label").value = item.reviewed;
    renderCredentialBox(null, item.id);
  } else if (item.review_state === "revoked") {
    stateLine.className = "review-state state-revoked";
    const cred = item.current_credential;
    stateLine.textContent = `这笔确认已撤销${
      cred ? `（原人工主题「${cred.revoked_label || "—"}」，凭据 ${cred.credential}）` : ""
    }：原反馈已恢复可再办，请重新选择主题保存复核。`;
    openRevoke.hidden = true;
    $("label").value = "";
    renderCredentialBox(cred, item.id);
  } else {
    stateLine.className = "review-state state-pending";
    stateLine.textContent = "尚未人工确认，可选择主题后保存复核。";
    openRevoke.hidden = true;
    $("label").value = item.reviewed || item.suggested || detail.receipt?.result?.suggested || "";
    renderCredentialBox(null, item.id);
  }

  // 受理未交付的预测：给出两种交付路径
  const deliverPanel = $("deliver-panel");
  deliverPanel.hidden = !(detail.receipt && detail.receipt.state === "accepted");

  renderReceipt(detail.receipt);
  renderRecompute(detail.recompute || null);
  $("result").scrollIntoView({ behavior: "smooth", block: "start" });
}

// ---- 近期反馈列表 ----
async function refresh() {
  const data = await api("/api/triage/recent");
  labels = data.labels || [];
  ensureLabelOptions();
  list(
    data.items,
    (el, row) => {
      const text = document.createElement("p");
      text.className = "feedback-text";
      text.textContent = `#${row.id} ${row.text}`;
      el.append(text);

      const machine = document.createElement("p");
      machine.className = "machine-line";
      machine.textContent = `机器建议：${row.suggested || "待判断"}${
        row.score != null ? `（${Math.round(Number(row.score) * 100)}%）` : ""
      }${row.example ? `｜命中样本：${row.example}` : ""}`;
      el.append(machine);

      if (row.review_state === "revoked" && row.current_credential) {
        const revoked = document.createElement("p");
        revoked.className = "review-badge badge-revoked";
        revoked.textContent = `已撤销：曾确认「${
          row.current_credential.revoked_label || "—"
        }」 · ${row.current_credential.credential || ""}`;
        el.append(revoked);
      } else if (row.reviewed) {
        const reviewed = document.createElement("p");
        reviewed.className = "review-badge";
        reviewed.textContent = `当前人工主题：${row.reviewed}`;
        el.append(reviewed);
      }

      const controls = document.createElement("div");
      controls.className = "controls card-controls";

      const open = button(
        row.reviewed && row.review_state !== "revoked"
          ? `查看复核 · ${row.reviewed}`
          : `复核 · ${row.suggested || "待判断"}`,
        "secondary",
        `open-${row.id}`,
      );
      open.addEventListener("click", () => {
        openItem(row.id).catch((e) => notify(e.message, true));
      });
      controls.append(open);

      if (row.review_state === "confirmed" && row.reviewed) {
        const revoke = button("撤销复核", "danger", `revoke-${row.id}`);
        revoke.addEventListener("click", async () => {
          revoke.disabled = true;
          try {
            const result = await api(`/api/triage/${row.id}/revoke`, {});
            notify(result.message);
            await refreshCredentials();
            await refresh();
            if (selected === row.id) await openItem(row.id);
          } catch (e) {
            notify(e.message, true);
            revoke.disabled = false;
          }
        });
        controls.append(revoke);
      } else if (row.review_state === "revoked" && row.current_credential) {
        const again = button("凭凭据重新确认", "secondary", `reconfirm-${row.id}`);
        again.addEventListener("click", () => {
          openItem(row.id)
            .then(focusReview)
            .catch((e) => notify(e.message, true));
        });
        controls.append(again);
      }

      el.append(controls);
    },
    "尚无反馈。",
  );
}

// ---- 撤销凭据列表 ----
async function refreshCredentials() {
  const box = $("credentials");
  const data = await api("/api/triage/revocations");
  box.replaceChildren();
  if (!data.items || !data.items.length) {
    box.append(p("hint", "暂无撤销凭据。客服撤销一次人工确认后，凭据会登记在这里。"));
    return;
  }
  for (const cred of data.items) {
    const article = document.createElement("article");
    article.className = "credential-card";
    const head = document.createElement("div");
    head.className = "credential-head";
    const code = document.createElement("strong");
    code.className = "credential-code";
    code.textContent = cred.credential;
    const ref = document.createElement("span");
    ref.className = "id-badge";
    ref.textContent = `反馈 #${cred.item_id}`;
    head.append(code, ref);
    article.append(head);
    article.append(
      p(
        "hint",
        `撤销人工主题「${cred.revoked_label}」 · 签发 ${cred.issued_at || "—"} · 操作人 ${
          cred.operator || "客服"
        }${cred.reason ? ` · 原因：${cred.reason}` : ""}`,
      ),
    );
    article.append(p("credential-text", cred.item_text || cred.text));
    const back = button(
      `返回 #${cred.item_id} 重新确认`,
      "secondary",
      `credential-return-list-${cred.item_id}`,
    );
    back.addEventListener("click", () => {
      openItem(cred.item_id)
        .then(focusReview)
        .catch((e) => notify(e.message, true));
    });
    article.append(back);
    box.append(article);
  }
}

// ---- 事件绑定 ----
action($("form"), "submit", async () => {
  const item = await api("/api/triage/predict", { text: $("message").value });
  await refresh();
  await openItem(item.id);
  notify("预测已保存，取样回执已记录");
});

action($("review"), "submit", async () => {
  if (!selected) throw new Error("请先打开一条反馈");
  if (!$("label").value) throw new Error("请选择确认的主题");
  await api(`/api/triage/${selected}/review`, {
    label: $("label").value,
    operator: "客服",
  });
  notify("复核已保存，后续判断将使用该样本");
  await refresh();
  await refreshCredentials();
  await openItem(selected);
});

$("open-revoke").addEventListener("click", () => {
  $("revoke-panel").hidden = false;
  $("revoke-reason").focus();
});

$("cancel-revoke").addEventListener("click", () => {
  $("revoke-panel").hidden = true;
  $("revoke-reason").value = "";
});

action($("revoke-panel"), "submit", async () => {
  if (!selected) throw new Error("请先打开一条反馈");
  const result = await api(`/api/triage/${selected}/revoke`, {
    reason: $("revoke-reason").value,
    operator: "客服",
  });
  $("revoke-panel").hidden = true;
  $("revoke-reason").value = "";
  notify(result.message);
  await refreshCredentials();
  await refresh();
  await openItem(selected);
});

action($("recompute-btn"), "click", async () => {
  if (!selected) throw new Error("请先打开一条反馈");
  const payload = await api(`/api/triage/${selected}/recompute`, {});
  renderRecompute(payload);
  notify("已按当前有效来源重新计算，旧预测回显未被改写");
});

$("deliver-original").addEventListener("click", async () => {
  if (!selected) return;
  try {
    const result = await api(`/api/triage/${selected}/deliver`, { mode: "original" });
    notify(result.message);
    await refresh();
    await openItem(selected);
  } catch (e) {
    notify(e.message, true);
  }
});

$("deliver-recompute").addEventListener("click", async () => {
  if (!selected) return;
  try {
    const result = await api(`/api/triage/${selected}/deliver`, { mode: "recompute" });
    notify(result.message);
    await refresh();
    await openItem(selected);
  } catch (e) {
    notify(e.message, true);
  }
});

refresh()
  .then(refreshCredentials)
  .catch((e) => notify(e.message, true));
