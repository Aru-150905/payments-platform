// payments-platform local console — plain JS, no build step, no framework.
// Talks straight to the FastAPI backend (app/main.py's CORSMiddleware is
// wide open specifically so this file can be opened from anywhere: disk,
// a throwaway `python -m http.server`, whatever).

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

// --- persisted connection settings ------------------------------------------

const apiBaseInput = $("#api-base");
const apiKeyInput = $("#api-key");
apiBaseInput.value = localStorage.getItem("pp_api_base") || apiBaseInput.value;
apiKeyInput.value = localStorage.getItem("pp_api_key") || apiKeyInput.value;
apiBaseInput.addEventListener("change", () => localStorage.setItem("pp_api_base", apiBaseInput.value.trim()));
apiKeyInput.addEventListener("change", () => localStorage.setItem("pp_api_key", apiKeyInput.value.trim()));

function apiBase() {
  return apiBaseInput.value.trim().replace(/\/+$/, "");
}

// Select-all on focus for number inputs: without this, clicking into a
// field that already holds a value from a previous (especially a FAILED,
// deliberately-not-cleared — see the order/payment submit handlers) attempt
// and typing appends instead of replacing, e.g. an old "10" plus a typed
// "5" silently becoming "105".
document.addEventListener("focusin", (e) => {
  if (e.target.tagName === "INPUT" && e.target.type === "number") {
    e.target.select();
  }
});

// --- toasts -------------------------------------------------------------

function toast(message, kind = "info") {
  const stack = $("#toast-stack");
  const el = document.createElement("div");
  el.className = `toast ${kind}`;
  el.textContent = message;
  stack.appendChild(el);
  setTimeout(() => el.remove(), 5000);
}

// --- API helper -----------------------------------------------------------
//
// Every write endpoint needs X-API-Key (app/api/auth.py); order/payment
// creation additionally needs a fresh Idempotency-Key per logical attempt —
// generated here, once per form submit, never reused across retries within
// the same click.

async function api(method, path, { body, idempotencyKey, query } = {}) {
  let url = apiBase() + path;
  if (query) {
    const qs = new URLSearchParams(
      Object.entries(query).filter(([, v]) => v !== undefined && v !== null && v !== "")
    ).toString();
    if (qs) url += `?${qs}`;
  }

  const headers = { "Content-Type": "application/json", "X-API-Key": apiKeyInput.value.trim() };
  if (idempotencyKey) headers["Idempotency-Key"] = idempotencyKey;

  const res = await fetch(url, {
    method,
    headers,
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });

  let data = null;
  const text = await res.text();
  if (text) {
    try { data = JSON.parse(text); } catch { data = text; }
  }

  if (!res.ok) {
    const detail =
      (data && (data.detail || data.error)) ||
      (typeof data === "string" ? data : `HTTP ${res.status}`);
    const message = Array.isArray(detail)
      ? detail.map((d) => d.msg || JSON.stringify(d)).join("; ")
      : String(detail);
    throw new Error(message);
  }
  return data;
}

function newIdempotencyKey() {
  return (crypto.randomUUID ? crypto.randomUUID() : `${Date.now()}-${Math.random().toString(36).slice(2)}`);
}

function shortId(id) {
  return id ? id.slice(0, 8) : "";
}

function money(minor) {
  return (minor / 100).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

// --- health polling ---------------------------------------------------------

async function checkHealth() {
  const dot = $("#status-dot");
  const label = $("#last-checked");
  try {
    const res = await fetch(apiBase() + "/health/live");
    if (res.ok) {
      dot.className = "dot up";
      label.textContent = `connected · ${new Date().toLocaleTimeString()}`;
    } else {
      throw new Error("not ok");
    }
  } catch {
    dot.className = "dot down";
    label.textContent = "cannot reach API";
  }
}

// --- tabs -------------------------------------------------------------------

$$(".tab-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    $$(".tab-btn").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    $$(".panel").forEach((p) => p.classList.remove("active"));
    $(`#panel-${btn.dataset.tab}`).classList.add("active");
  });
});

// --- status badges ------------------------------------------------------

const STATUS_CLASS = {
  captured: "ok", filled: "ok",
  authorized: "info", open: "info", partially_filled: "warn",
  voided: "danger", cancelled: "danger", failed: "danger",
  refunded: "warn", initiated: "warn",
};

function badge(status) {
  const cls = STATUS_CLASS[status] || "info";
  return `<span class="badge ${cls}">${status.replace(/_/g, " ")}</span>`;
}

// --- shared state ---------------------------------------------------------

let accounts = [];
let payments = [];
let instruments = [];
let orders = [];
let trades = [];
let selectedInstrumentId = null;

const isPositionAccount = (a) => a.name.startsWith("position:");

// A position account's balance_minor is a whole-unit QUANTITY (shares of an
// instrument — see ADR 0008 Decision 4: `currency` there is the instrument
// symbol, not a real currency), not currency minor units. money() dividing
// it by 100 would show "5 shares" as "0.05" — quietly wrong, not just
// cosmetic, since it's the same column a cash balance renders in.
function balanceDisplay(account) {
  return isPositionAccount(account) ? String(account.balance_minor) : money(account.balance_minor);
}

// ============================================================================
// ACCOUNTS
// ============================================================================

async function loadAccounts() {
  accounts = await api("GET", "/accounts");
  renderAccounts();
  fillAccountDropdowns();
}

function renderAccounts() {
  $("#accounts-count").textContent = accounts.length;
  const body = $("#accounts-body");
  if (!accounts.length) {
    body.innerHTML = `<tr class="empty-row"><td colspan="5">No accounts yet — create one on the left</td></tr>`;
    return;
  }
  body.innerHTML = accounts.map((a) => `
    <tr>
      <td>${a.owner_id}</td>
      <td>${a.name}${isPositionAccount(a) ? ' <span class="badge info">position</span>' : ""}</td>
      <td>${a.currency}</td>
      <td class="num ${a.balance_minor < 0 ? "neg" : ""}">${balanceDisplay(a)}</td>
      <td class="mono" title="${a.id}">${shortId(a.id)}</td>
    </tr>
  `).join("");
}

function fillAccountDropdowns() {
  const cashOnly = accounts.filter((a) => !isPositionAccount(a));
  const opt = (a) => `<option value="${a.id}">${a.owner_id} — ${a.name} (${a.currency}) — ${shortId(a.id)}</option>`;

  for (const sel of [
    $("#pay-payer"), $("#pay-payee"), $("#order-account"),
    $("#sub-payer"), $("#sub-payee"), $("#split-payer"), $("#limit-account"),
  ]) {
    const prev = sel.value;
    sel.innerHTML = cashOnly.length
      ? cashOnly.map(opt).join("")
      : `<option value="">No cash accounts yet</option>`;
    if (cashOnly.some((a) => a.id === prev)) sel.value = prev;
  }

  // "You are" for the voice split — no login (ADR 0007 Decision 4), so the
  // UI has to ask which account "I" resolves to. Own <select>, not folded
  // into the loop above: it has no "no cash accounts yet" placeholder value
  // that would make sense to send as speaker_account_id.
  const speakerSel = $("#voice-speaker");
  const prevSpeaker = speakerSel.value;
  speakerSel.innerHTML = cashOnly.map(opt).join("");
  if (cashOnly.some((a) => a.id === prevSpeaker)) speakerSel.value = prevSpeaker;

  renderSplitParticipants(cashOnly);
}

$("#form-account").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    const account = await api("POST", "/accounts", {
      body: {
        owner_id: $("#acc-owner").value.trim(),
        name: $("#acc-name").value.trim(),
        account_type: $("#acc-type").value,
        currency: $("#acc-currency").value.trim().toUpperCase(),
        allow_negative: $("#acc-negative").checked,
      },
    });

    const daily = $("#acc-daily-limit").value;
    const monthly = $("#acc-monthly-limit").value;
    if (daily || monthly) {
      await api("PUT", `/accounts/${account.id}/limit`, {
        body: {
          daily_limit_minor: daily ? Number(daily) : null,
          monthly_limit_minor: monthly ? Number(monthly) : null,
        },
      });
    }

    toast("Account created", "success");
    $("#form-account").reset();
    $("#acc-name").value = "wallet";
    $("#acc-currency").value = "INR";
    await loadAccounts();
  } catch (err) {
    toast(err.message, "error");
  }
});

// ============================================================================
// SPENDING LIMITS
// ============================================================================

async function loadLimit() {
  const accountId = $("#limit-account").value;
  if (!accountId) { toast("Create a cash account first", "error"); return; }
  const limit = await api("GET", `/accounts/${accountId}/limit`);
  $("#limit-daily").value = limit.daily_limit_minor ?? "";
  $("#limit-monthly").value = limit.monthly_limit_minor ?? "";
  renderLimitStats(limit);
}

function renderLimitStats(limit) {
  const pct = (spent, cap) => (cap ? Math.min(100, Math.round((spent / cap) * 100)) : null);
  const stat = (label, spent, cap) => {
    const p = pct(spent, cap);
    const value = cap != null
      ? `${money(spent)} / ${money(cap)}${p != null ? ` (${p}%)` : ""}`
      : `${money(spent)} spent — no limit`;
    return `<div class="stat"><div class="label">${label}</div><div class="value ${p != null && p >= 100 ? "neg" : ""}">${value}</div></div>`;
  };
  $("#limit-stats").innerHTML =
    stat("Today", limit.spent_today_minor, limit.daily_limit_minor) +
    stat("This month", limit.spent_this_month_minor, limit.monthly_limit_minor);
}

$("#btn-load-limit").addEventListener("click", async () => {
  try {
    await loadLimit();
  } catch (err) {
    toast(err.message, "error");
  }
});

$("#btn-save-limit").addEventListener("click", async () => {
  const accountId = $("#limit-account").value;
  if (!accountId) { toast("Create a cash account first", "error"); return; }
  try {
    const daily = $("#limit-daily").value;
    const monthly = $("#limit-monthly").value;
    const limit = await api("PUT", `/accounts/${accountId}/limit`, {
      body: {
        daily_limit_minor: daily ? Number(daily) : null,
        monthly_limit_minor: monthly ? Number(monthly) : null,
      },
    });
    renderLimitStats(limit);
    toast("Limit saved", "success");
  } catch (err) {
    toast(err.message, "error");
  }
});

// ============================================================================
// PAYMENTS
// ============================================================================

async function loadPayments() {
  payments = await api("GET", "/payments");
  renderPayments();
}

function renderPayments() {
  $("#payments-count").textContent = payments.length;
  const body = $("#payments-body");
  if (!payments.length) {
    body.innerHTML = `<tr class="empty-row"><td colspan="5">No payments yet</td></tr>`;
    return;
  }
  body.innerHTML = payments.map((p) => `
    <tr>
      <td>${badge(p.status)}</td>
      <td class="num">${money(p.amount_minor)}</td>
      <td>${p.currency}</td>
      <td class="mono" title="${p.id}">${shortId(p.id)}</td>
      <td>
        ${p.status === "authorized" ? `
          <button class="btn small" data-capture="${p.id}">Capture</button>
          <button class="btn small danger-outline" data-void="${p.id}">Void</button>
        ` : ""}
      </td>
    </tr>
  `).join("");
}

$("#form-payment").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    await api("POST", "/payments", {
      idempotencyKey: newIdempotencyKey(),
      body: {
        payer_account_id: $("#pay-payer").value,
        payee_account_id: $("#pay-payee").value,
        amount_minor: Number($("#pay-amount").value),
        currency: $("#pay-currency").value.trim().toUpperCase(),
      },
    });
    toast("Payment authorized", "success");
    $("#pay-amount").value = "";
    await Promise.all([loadPayments(), loadAccounts()]);
  } catch (err) {
    toast(err.message, "error");
  }
});

$("#payments-body").addEventListener("click", async (e) => {
  const capture = e.target.dataset.capture;
  const voidId = e.target.dataset.void;
  try {
    if (capture) {
      await api("POST", `/payments/${capture}/capture`);
      toast("Payment captured", "success");
    } else if (voidId) {
      await api("POST", `/payments/${voidId}/void`);
      toast("Payment voided", "success");
    } else {
      return;
    }
    await Promise.all([loadPayments(), loadAccounts()]);
  } catch (err) {
    toast(err.message, "error");
  }
});

// ============================================================================
// TRADING
// ============================================================================

async function loadInstruments() {
  instruments = await api("GET", "/instruments");
  const sel = $("#instrument-select");
  const prev = selectedInstrumentId;
  sel.innerHTML = instruments.length
    ? instruments.map((i) => `<option value="${i.id}">${i.symbol} / ${i.quote_currency}</option>`).join("")
    : `<option value="">No instruments yet</option>`;

  if (instruments.some((i) => i.id === prev)) {
    sel.value = prev;
  } else {
    selectedInstrumentId = instruments[0]?.id || null;
    sel.value = selectedInstrumentId || "";
  }
  await loadTradingData();
}

$("#instrument-select").addEventListener("change", async (e) => {
  selectedInstrumentId = e.target.value || null;
  await loadTradingData();
});

$("#btn-create-instrument").addEventListener("click", async () => {
  const symbol = $("#new-symbol").value.trim().toUpperCase();
  const quote = $("#new-quote-ccy").value.trim().toUpperCase();
  if (!symbol) { toast("Enter a symbol first", "error"); return; }
  try {
    const instrument = await api("POST", "/instruments", { body: { symbol, quote_currency: quote } });
    toast(`Instrument ${instrument.symbol} created`, "success");
    $("#new-symbol").value = "";
    selectedInstrumentId = instrument.id;
    await loadInstruments();
  } catch (err) {
    toast(err.message, "error");
  }
});

async function loadTradingData() {
  if (!selectedInstrumentId) {
    orders = []; trades = [];
    renderOrders(); renderTrades(); renderOrderBook(); renderInstrumentStats();
    return;
  }
  [orders, trades] = await Promise.all([
    api("GET", "/orders", { query: { instrument_id: selectedInstrumentId } }),
    api("GET", "/trades", { query: { instrument_id: selectedInstrumentId } }),
  ]);
  renderOrders();
  renderTrades();
  renderOrderBook();
  renderInstrumentStats();
}

function renderInstrumentStats() {
  const box = $("#instrument-stats");
  if (!selectedInstrumentId) { box.innerHTML = ""; return; }
  const instrument = instruments.find((i) => i.id === selectedInstrumentId);
  const openOrders = orders.filter((o) => o.status === "open" || o.status === "partially_filled");
  const lastTrade = trades[0];
  box.innerHTML = `
    <div class="stat"><div class="label">Symbol</div><div class="value">${instrument?.symbol ?? "—"}</div></div>
    <div class="stat"><div class="label">Last price</div><div class="value">${lastTrade ? money(lastTrade.price_minor) : "—"}</div></div>
    <div class="stat"><div class="label">Resting orders</div><div class="value">${openOrders.length}</div></div>
    <div class="stat"><div class="label">Trades</div><div class="value">${trades.length}</div></div>
  `;
}

function renderOrderBook() {
  const resting = orders.filter((o) => o.status === "open" || o.status === "partially_filled");
  const bids = resting
    .filter((o) => o.side === "buy")
    .sort((a, b) => (b.limit_price_minor - a.limit_price_minor) || (a.sequence - b.sequence));
  const asks = resting
    .filter((o) => o.side === "sell")
    .sort((a, b) => (a.limit_price_minor - b.limit_price_minor) || (a.sequence - b.sequence));

  const maxQty = Math.max(1, ...resting.map((o) => o.quantity - o.filled_quantity));

  const row = (o) => {
    const remaining = o.quantity - o.filled_quantity;
    const pct = Math.round((remaining / maxQty) * 100);
    return `<div class="book-row" style="--pct:${pct}%"><span>${money(o.limit_price_minor)}</span><span>${remaining}</span></div>`;
  };

  $("#book-bids").innerHTML = bids.length ? bids.map(row).join("") : `<p class="hint">No bids</p>`;
  $("#book-asks").innerHTML = asks.length ? asks.map(row).join("") : `<p class="hint">No asks</p>`;
}

function renderOrders() {
  $("#orders-count").textContent = orders.length;
  const body = $("#orders-body");
  if (!orders.length) {
    body.innerHTML = `<tr class="empty-row"><td colspan="8">No orders for this instrument yet</td></tr>`;
    return;
  }
  body.innerHTML = orders.map((o) => `
    <tr>
      <td class="mono">${o.sequence}</td>
      <td><span class="badge side-${o.side}">${o.side}</span></td>
      <td>${o.order_type}</td>
      <td class="num">${o.limit_price_minor != null ? money(o.limit_price_minor) : "market"}</td>
      <td class="num">${o.quantity}</td>
      <td class="num">${o.filled_quantity}</td>
      <td>${badge(o.status)}</td>
      <td class="mono" title="${o.id}">${shortId(o.id)}</td>
    </tr>
  `).join("");
}

function renderTrades() {
  $("#trades-count").textContent = trades.length;
  const body = $("#trades-body");
  if (!trades.length) {
    body.innerHTML = `<tr class="empty-row"><td colspan="4">No trades for this instrument yet</td></tr>`;
    return;
  }
  body.innerHTML = trades.map((t) => `
    <tr>
      <td class="num">${money(t.price_minor)}</td>
      <td class="num">${t.quantity}</td>
      <td class="mono" title="${t.buy_order_id}">${shortId(t.buy_order_id)}</td>
      <td class="mono" title="${t.sell_order_id}">${shortId(t.sell_order_id)}</td>
    </tr>
  `).join("");
}

// --- order form: side/type segmented toggles -------------------------------

let orderSide = "buy";
let orderType = "limit";

function wireSegmented(containerId, onChange) {
  const container = $(`#${containerId}`);
  $$("button", container).forEach((btn) => {
    btn.addEventListener("click", () => {
      $$("button", container).forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      onChange(btn.dataset.value);
    });
  });
}

wireSegmented("side-toggle", (v) => { orderSide = v; });
wireSegmented("type-toggle", (v) => {
  orderType = v;
  const priceField = $("#price-field");
  const priceInput = $("#order-price");
  if (v === "market") {
    priceField.style.opacity = "0.4";
    priceInput.disabled = true;
    priceInput.value = "";
  } else {
    priceField.style.opacity = "1";
    priceInput.disabled = false;
  }
});

$("#form-order").addEventListener("submit", async (e) => {
  e.preventDefault();
  if (!selectedInstrumentId) { toast("Create or select an instrument first", "error"); return; }
  const cashAccount = $("#order-account").value;
  if (!cashAccount) { toast("Create a cash account first", "error"); return; }

  const body = {
    instrument_id: selectedInstrumentId,
    cash_account_id: cashAccount,
    side: orderSide,
    order_type: orderType,
    quantity: Number($("#order-qty").value),
  };
  if (orderType === "limit") {
    body.limit_price_minor = Number($("#order-price").value);
  }

  try {
    const order = await api("POST", "/orders", { idempotencyKey: newIdempotencyKey(), body });
    toast(`Order ${shortId(order.id)} → ${order.status}`, "success");
    $("#order-qty").value = "";
    await Promise.all([loadTradingData(), loadAccounts()]);
  } catch (err) {
    toast(err.message, "error");
  }
});

// ============================================================================
// FRAUD REVIEW
// ============================================================================

let flags = [];

async function loadFraud() {
  const flagStatus = $("#fraud-filter").value;
  flags = await api("GET", "/fraud/flags", { query: { flag_status: flagStatus } });
  renderFraud();
}

function renderFraud() {
  $("#fraud-count").textContent = flags.length;
  const body = $("#fraud-body");
  if (!flags.length) {
    body.innerHTML = `<tr class="empty-row"><td colspan="6">No flagged payments</td></tr>`;
    return;
  }
  body.innerHTML = flags.map((f) => `
    <tr>
      <td><span class="badge warn">${f.reason.replace(/_/g, " ")}</span></td>
      <td>${f.detail}</td>
      <td class="num">${money(f.amount_minor)} ${f.currency}</td>
      <td>${badge(f.payment_status)}</td>
      <td>${badge(f.status)}</td>
      <td>
        ${f.status === "pending" ? `
          <button class="btn small" data-approve="${f.id}">Approve</button>
          <button class="btn small danger-outline" data-block="${f.id}">Block</button>
        ` : ""}
      </td>
    </tr>
  `).join("");
}

$("#fraud-filter").addEventListener("change", () => loadFraud().catch((err) => toast(err.message, "error")));

$("#fraud-body").addEventListener("click", async (e) => {
  const approve = e.target.dataset.approve;
  const block = e.target.dataset.block;
  try {
    if (approve) {
      await api("POST", `/fraud/flags/${approve}/approve`);
      toast("Flag approved", "success");
    } else if (block) {
      await api("POST", `/fraud/flags/${block}/block`);
      toast("Payment voided, flag blocked", "success");
    } else {
      return;
    }
    await loadFraud();
  } catch (err) {
    toast(err.message, "error");
  }
});

// ============================================================================
// SUBSCRIPTIONS
// ============================================================================

let subscriptions = [];

const SUB_INTERVAL_LABEL = {
  30: "30s", 300: "5m", 86400: "1 day", 604800: "7 days", 2592000: "30 days",
};

function intervalLabel(seconds) {
  return SUB_INTERVAL_LABEL[seconds] || `${seconds}s`;
}

async function loadSubscriptions() {
  subscriptions = await api("GET", "/subscriptions");
  renderSubscriptions();
}

function renderSubscriptions() {
  $("#subscriptions-count").textContent = subscriptions.length;
  const body = $("#subscriptions-body");
  if (!subscriptions.length) {
    body.innerHTML = `<tr class="empty-row"><td colspan="7">No subscriptions yet</td></tr>`;
    return;
  }
  body.innerHTML = subscriptions.map((s) => `
    <tr>
      <td class="num">${money(s.amount_minor)} ${s.currency}</td>
      <td>${intervalLabel(s.interval_seconds)}</td>
      <td class="mono">${new Date(s.next_run_at).toLocaleString()}</td>
      <td class="num">${s.cycle_number}</td>
      <td class="num">${s.failure_count}</td>
      <td>${badge(s.status)}</td>
      <td>
        ${s.status !== "cancelled" ? `<button class="btn small danger-outline" data-cancel-sub="${s.id}">Cancel</button>` : ""}
      </td>
    </tr>
  `).join("");
}

$("#form-subscription").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    await api("POST", "/subscriptions", {
      idempotencyKey: newIdempotencyKey(),
      body: {
        payer_account_id: $("#sub-payer").value,
        payee_account_id: $("#sub-payee").value,
        amount_minor: Number($("#sub-amount").value),
        currency: $("#sub-currency").value.trim().toUpperCase(),
        interval_seconds: Number($("#sub-interval").value),
      },
    });
    toast("Subscription created", "success");
    $("#sub-amount").value = "";
    await loadSubscriptions();
  } catch (err) {
    toast(err.message, "error");
  }
});

$("#subscriptions-body").addEventListener("click", async (e) => {
  const cancelId = e.target.dataset.cancelSub;
  if (!cancelId) return;
  try {
    await api("POST", `/subscriptions/${cancelId}/cancel`);
    toast("Subscription cancelled", "success");
    await loadSubscriptions();
  } catch (err) {
    toast(err.message, "error");
  }
});

// ============================================================================
// SPLIT BILL
// ============================================================================

let splits = [];
// account_id -> display name typed into the "who had what" description —
// defaults to owner_id, since that's the only human-readable label an
// account actually has here.
let splitParticipantNames = {};

function renderSplitParticipants(cashOnly) {
  const box = $("#split-participants");
  if (!cashOnly.length) {
    box.innerHTML = `<p class="hint">Create a cash account first.</p>`;
    return;
  }
  box.innerHTML = cashOnly.map((a) => {
    const checked = splitParticipantNames[a.id] !== undefined;
    const name = splitParticipantNames[a.id] ?? a.owner_id;
    return `
      <div class="share-row">
        <input type="checkbox" data-split-participant="${a.id}" ${checked ? "checked" : ""} />
        <span class="share-name">${a.owner_id} — ${a.name} (${shortId(a.id)})</span>
        <input type="text" data-split-name="${a.id}" value="${name}" placeholder="name used in description" style="width:140px" />
      </div>
    `;
  }).join("");
}

// Persists checkbox/name-input state into splitParticipantNames as the user
// edits it — without this, ANY accounts reload (settling a share, creating
// an account, a manual refresh) calls fillAccountDropdowns() ->
// renderSplitParticipants(), which would otherwise rebuild the list from
// scratch and silently wipe out whichever boxes the user had just checked.
// "input" covers text-as-you-type; checkboxes fire it too in every
// evergreen browser, so one listener handles both cases.
$("#split-participants").addEventListener("input", (e) => {
  const checkbox = e.target.closest("[data-split-participant]");
  const nameInput = e.target.closest("[data-split-name]");
  if (checkbox) {
    const accountId = checkbox.dataset.splitParticipant;
    if (checkbox.checked) {
      const existingNameInput = $(`[data-split-name="${accountId}"]`);
      splitParticipantNames[accountId] = existingNameInput?.value || accountId;
    } else {
      delete splitParticipantNames[accountId];
    }
  } else if (nameInput) {
    const accountId = nameInput.dataset.splitName;
    if (accountId in splitParticipantNames) splitParticipantNames[accountId] = nameInput.value;
  }
});

function selectedSplitParticipants() {
  return $$("[data-split-participant]", $("#split-participants"))
    .filter((cb) => cb.checked)
    .map((cb) => {
      const accountId = cb.dataset.splitParticipant;
      const nameInput = $(`[data-split-name="${accountId}"]`);
      return { account_id: accountId, name: (nameInput.value || accountId).trim() };
    });
}

function renderShareInputs(shares, participants) {
  const box = $("#split-shares");
  if (!participants.length) {
    box.innerHTML = `<p class="hint">Pick participants above first.</p>`;
    return;
  }
  box.innerHTML = participants.map((p) => `
    <div class="share-row">
      <span class="share-name">${p.name}</span>
      <input type="number" min="0" data-share-account="${p.account_id}" value="${shares[p.account_id] ?? ""}" />
    </div>
  `).join("");
}

$("#btn-suggest-split").addEventListener("click", async () => {
  const participants = selectedSplitParticipants();
  if (!participants.length) { toast("Pick at least one participant", "error"); return; }
  const totalMinor = Number($("#split-total").value);
  if (!totalMinor) { toast("Enter the total first", "error"); return; }
  try {
    const suggestion = await api("POST", "/bill-splits/suggest", {
      body: {
        description: $("#split-narrative").value.trim(),
        total_minor: totalMinor,
        participants,
      },
    });
    renderShareInputs(suggestion.shares, participants);
    $("#split-suggestion-note").textContent = suggestion.note;
  } catch (err) {
    toast(err.message, "error");
  }
});

$("#form-split").addEventListener("submit", async (e) => {
  e.preventDefault();
  const participants = selectedSplitParticipants();
  if (!participants.length) { toast("Pick at least one participant", "error"); return; }

  const shareInputs = $$("[data-share-account]", $("#split-shares"));
  if (!shareInputs.length) { toast("Click \"Suggest split\" first, then adjust if needed", "error"); return; }

  const shares = shareInputs.map((input) => ({
    account_id: input.dataset.shareAccount,
    share_minor: Number(input.value),
  }));
  const totalMinor = Number($("#split-total").value);
  const shareSum = shares.reduce((sum, s) => sum + s.share_minor, 0);
  if (shareSum !== totalMinor) {
    toast(`Shares add up to ${money(shareSum)}, not ${money(totalMinor)} — adjust before creating`, "error");
    return;
  }

  try {
    await api("POST", "/bill-splits", {
      idempotencyKey: newIdempotencyKey(),
      body: {
        payer_account_id: $("#split-payer").value,
        description: $("#split-description").value.trim(),
        total_minor: totalMinor,
        currency: $("#split-currency").value.trim().toUpperCase(),
        shares,
        group_id: $("#split-group").value || undefined,
      },
    });
    toast("Split created", "success");
    $("#form-split").reset();
    $("#split-currency").value = "INR";
    $("#split-shares").innerHTML = "";
    $("#split-suggestion-note").textContent = "";
    $("#voice-transcript").textContent = "";
    $("#voice-note").textContent = "";
    await loadSplits();
    if (selectedGroupId) await openGroup(selectedGroupId);
  } catch (err) {
    toast(err.message, "error");
  }
});

async function loadSplits() {
  splits = await api("GET", "/bill-splits");
  renderSplits();
}

function renderSplits() {
  $("#splits-count").textContent = splits.length;
  const list = $("#splits-list");
  if (!splits.length) {
    list.innerHTML = `<p class="hint">No splits yet</p>`;
    return;
  }
  list.innerHTML = splits.map((s) => `
    <div class="split-card">
      <div class="split-header">
        <span class="desc">${s.description}</span>
        <span class="mono">${money(s.total_minor)} ${s.currency}</span>
      </div>
      ${s.shares.map((share) => `
        <div class="split-share-row">
          <span>${accountLabel(share.account_id)}</span>
          <span>
            ${money(share.share_minor)}
            ${share.status === "settled"
              ? `<span class="badge ok">settled</span>`
              : s.settles_via_group
              ? `<span class="hint">settle in Groups</span>`
              : `<button class="btn small" data-settle-share="${share.id}">Settle</button>`}
          </span>
        </div>
      `).join("")}
    </div>
  `).join("");
}

function accountLabel(accountId) {
  const account = accounts.find((a) => a.id === accountId);
  return account ? `${account.owner_id} — ${account.name}` : shortId(accountId);
}

$("#splits-list").addEventListener("click", async (e) => {
  const shareId = e.target.dataset.settleShare;
  if (!shareId) return;
  try {
    await api("POST", `/bill-splits/shares/${shareId}/settle`, { idempotencyKey: newIdempotencyKey() });
    toast("Share settled", "success");
    await Promise.all([loadSplits(), loadAccounts()]);
  } catch (err) {
    toast(err.message, "error");
  }
});

// ============================================================================
// CONTACT SEARCH — reusable: split participants, group members.
//
// account IS this system's only concept of "contact" (ADR 0014 Decision 1
// — no separate user/auth model, see ADR 0007 Decision 4). Searching by
// name is GET /accounts?q=..., a case-insensitive substring match on
// owner_id, capped server-side at 20 results.
// ============================================================================

function attachContactSearch(inputEl, resultsEl, { exclude = () => false, onSelect }) {
  let debounceTimer;
  let lastResults = [];

  function hideResults() {
    resultsEl.hidden = true;
    resultsEl.innerHTML = "";
  }

  inputEl.addEventListener("input", () => {
    clearTimeout(debounceTimer);
    const q = inputEl.value.trim();
    if (!q) { hideResults(); return; }
    debounceTimer = setTimeout(async () => {
      try {
        const matches = await api("GET", "/accounts", { query: { q } });
        lastResults = matches.filter((a) => !isPositionAccount(a) && !exclude(a));
        resultsEl.innerHTML = lastResults.length
          ? lastResults.map((a) => `
              <div class="contact-result" data-contact-id="${a.id}">
                <strong>${a.owner_id}</strong>
                <span class="hint">${a.name} &middot; ${a.currency}</span>
              </div>
            `).join("")
          : `<div class="contact-result empty">No matching contacts</div>`;
        resultsEl.hidden = false;
      } catch (err) {
        toast(err.message, "error");
      }
    }, 250);
  });

  resultsEl.addEventListener("click", (e) => {
    const row = e.target.closest("[data-contact-id]");
    if (!row) return;
    const account = lastResults.find((a) => a.id === row.dataset.contactId);
    if (!account) return;
    onSelect(account);
    inputEl.value = "";
    hideResults();
  });

  document.addEventListener("click", (e) => {
    if (e.target !== inputEl && !resultsEl.contains(e.target)) hideResults();
  });
}

// Picking a contact here checks them in the EXISTING checkbox list (same
// splitParticipantNames state that list already tracks) rather than being a
// second, parallel selection mechanism the submit handler would also have
// to know about.
attachContactSearch($("#split-contact-search"), $("#split-contact-results"), {
  exclude: (a) => splitParticipantNames[a.id] !== undefined,
  onSelect: (account) => {
    splitParticipantNames[account.id] = account.owner_id;
    renderSplitParticipants(accounts.filter((a) => !isPositionAccount(a)));
  },
});

// ============================================================================
// GROUPS — see docs/adr/0014-groups-and-smart-settlement.md
// ============================================================================

let groups = [];
let selectedGroupId = null;
let groupMembersPicked = {}; // account_id -> owner_id, for the new-group form only

function renderGroupMembersPicked() {
  const box = $("#group-members-picked");
  const ids = Object.keys(groupMembersPicked);
  box.innerHTML = ids.length
    ? ids.map((id) => `
        <span class="picked-chip">${groupMembersPicked[id]}<button type="button" data-remove-member="${id}">&times;</button></span>
      `).join("")
    : `<p class="hint">No members added yet.</p>`;
}

$("#group-members-picked").addEventListener("click", (e) => {
  const id = e.target.dataset.removeMember;
  if (!id) return;
  delete groupMembersPicked[id];
  renderGroupMembersPicked();
});

attachContactSearch($("#group-contact-search"), $("#group-contact-results"), {
  exclude: (a) => groupMembersPicked[a.id] !== undefined,
  onSelect: (account) => {
    groupMembersPicked[account.id] = account.owner_id;
    renderGroupMembersPicked();
  },
});

$("#form-group").addEventListener("submit", async (e) => {
  e.preventDefault();
  const memberIds = Object.keys(groupMembersPicked);
  if (!memberIds.length) { toast("Add at least one member", "error"); return; }
  try {
    await api("POST", "/groups", {
      body: { name: $("#group-name").value.trim(), member_account_ids: memberIds },
    });
    toast("Group created", "success");
    $("#form-group").reset();
    groupMembersPicked = {};
    renderGroupMembersPicked();
    await loadGroups();
  } catch (err) {
    toast(err.message, "error");
  }
});

async function loadGroups() {
  groups = await api("GET", "/groups");
  renderGroups();
  fillGroupDropdown();
}

function renderGroups() {
  $("#groups-count").textContent = groups.length;
  const list = $("#groups-list");
  list.innerHTML = groups.length
    ? groups.map((g) => `
        <div class="split-card" data-open-group="${g.id}" style="cursor:pointer">
          <div class="split-header">
            <span class="desc">${g.name}</span>
            <span class="hint">${g.member_account_ids.length} member${g.member_account_ids.length === 1 ? "" : "s"}</span>
          </div>
          <p class="hint">${g.member_account_ids.map(accountLabel).join(", ")}</p>
        </div>
      `).join("")
    : `<p class="hint">No groups yet — create one on the left</p>`;
}

$("#groups-list").addEventListener("click", (e) => {
  const id = e.target.closest("[data-open-group]")?.dataset.openGroup;
  if (id) openGroup(id);
});

function fillGroupDropdown() {
  const select = $("#split-group");
  const prev = select.value;
  select.innerHTML = `<option value="">No group — standalone split</option>` +
    groups.map((g) => `<option value="${g.id}">${g.name}</option>`).join("");
  if (groups.some((g) => g.id === prev)) select.value = prev;
}

async function openGroup(groupId) {
  selectedGroupId = groupId;
  const group = groups.find((g) => g.id === groupId);
  if (!group) return;
  $("#group-detail-card").hidden = false;
  $("#group-detail-title").textContent = group.name;

  try {
    const settlement = await api("GET", `/groups/${groupId}/settlement`);
    renderGroupBalances(group, settlement);
    renderGroupSettlement(settlement);
  } catch (err) {
    toast(err.message, "error");
  }
}

function renderGroupBalances(group, settlement) {
  const box = $("#group-balances");
  box.innerHTML = group.member_account_ids.map((id) => {
    const net = settlement.net_balances[id] || 0;
    const cls = net > 0 ? "pos" : net < 0 ? "neg" : "";
    const label = net > 0 ? "is owed" : net < 0 ? "owes" : "settled up";
    return `
      <div class="stat">
        <div class="label">${accountLabel(id)}</div>
        <div class="value ${cls}">${net === 0 ? "—" : money(Math.abs(net))}</div>
        <div class="hint">${label}</div>
      </div>
    `;
  }).join("");
}

function renderGroupSettlement(settlement) {
  const body = $("#group-settlement-body");
  body.dataset.transfers = JSON.stringify(settlement.transfers);
  body.innerHTML = settlement.transfers.length
    ? settlement.transfers.map((t, i) => `
        <tr>
          <td>${accountLabel(t.debtor_account_id)}</td>
          <td>&rarr;</td>
          <td>${accountLabel(t.creditor_account_id)}</td>
          <td class="num">${money(t.amount_minor)}</td>
          <td><button class="btn small" data-settle-transfer="${i}">Settle</button></td>
        </tr>
      `).join("")
    : `<tr class="empty-row"><td colspan="5">Everyone's settled up</td></tr>`;
}

$("#group-settlement-body").addEventListener("click", async (e) => {
  const idx = e.target.dataset.settleTransfer;
  if (idx === undefined) return;
  const transfers = JSON.parse($("#group-settlement-body").dataset.transfers || "[]");
  const transfer = transfers[Number(idx)];
  if (!transfer) return;
  try {
    // Dedicated endpoint, not a raw POST /payments — settling a transfer
    // also has to RECORD that it happened (GroupSettlement), or this exact
    // debt reappears next time the balance is recomputed from the
    // still-OWED BillShares underneath it. See app/db/models.py's
    // GroupSettlement docstring — found by clicking this exact button
    // during manual testing and watching the number NOT move.
    const settlement = await api("POST", `/groups/${selectedGroupId}/settle`, {
      idempotencyKey: newIdempotencyKey(),
      body: {
        debtor_account_id: transfer.debtor_account_id,
        creditor_account_id: transfer.creditor_account_id,
        amount_minor: transfer.amount_minor,
      },
    });
    toast("Settled", "success");
    const group = groups.find((g) => g.id === selectedGroupId);
    renderGroupBalances(group, settlement);
    renderGroupSettlement(settlement);
    await Promise.all([loadAccounts(), loadPayments(), loadSplits()]);
  } catch (err) {
    toast(err.message, "error");
    // The plan on screen may be out of date, which is why it was refused.
    if (selectedGroupId) await openGroup(selectedGroupId);
  }
});

// ============================================================================
// VOICE SPLIT — Web Speech API (free, browser-native, Chrome) transcribes;
// the free rule-based parser (app/services/bill_split_ai.py::parse_voice_split,
// same "no paid API" philosophy as ADR 0012 Decision 2) turns the transcript
// into a draft. Nothing is created here — it only PRE-FILLS the existing
// "New split" form, so the review/edit/submit path is the one that already
// exists, not a second one to keep in sync with it.
//
// Typed fallback: browsers without the Web Speech API (Firefox, Safari)
// still get the full feature by typing the same sentence — the backend
// never distinguishes spoken from typed text, so this is the same one code
// path (applyVoiceTranscript) either way, not a second parser to maintain.
// ============================================================================

const SpeechRecognitionImpl = window.SpeechRecognition || window.webkitSpeechRecognition;

if (!SpeechRecognitionImpl) {
  $("#voice-support-badge").textContent = "unsupported";
  $("#voice-support-badge").className = "badge warn";
  $("#btn-voice-start").disabled = true;
  $("#btn-voice-start").title = "Your browser doesn't support the Web Speech API — try Chrome, or type your split below instead.";
  // The typed fallback goes through the exact same /bill-splits/parse-voice
  // endpoint (it can't tell spoken text from typed text — see
  // app/api/bill_split_routes.py's parse_voice docstring), so a browser
  // without speech recognition still gets the full feature, not a dead end.
  $("#voice-type-fallback").open = true;
} else {
  $("#voice-support-badge").textContent = "ready";
  $("#voice-support-badge").className = "badge ok";
}

$("#btn-voice-start").addEventListener("click", () => {
  if (!SpeechRecognitionImpl) return;
  const speakerId = $("#voice-speaker").value;
  if (!speakerId) { toast("Create an account first", "error"); return; }

  const recognizer = new SpeechRecognitionImpl();
  recognizer.lang = "en-US";
  // Interim results so the transcript fills in live while speaking, rather
  // than the box sitting empty until the whole sentence is done — the same
  // "review, don't wait" feedback everything else in this card provides.
  recognizer.interimResults = true;
  recognizer.maxAlternatives = 1;

  const btn = $("#btn-voice-start");
  btn.disabled = true;
  btn.textContent = "🎙️ Listening…";
  $("#voice-transcript").textContent = "";
  $("#voice-note").textContent = "";

  recognizer.onresult = (event) => {
    const result = event.results[event.results.length - 1];
    const transcript = result[0].transcript;
    // Ellipsis marks it as still-in-progress; only a final result is sent
    // to the parser, so a half-said sentence never produces a bad draft.
    $("#voice-transcript").textContent = result.isFinal ? `"${transcript}"` : `"${transcript}"…`;
    if (result.isFinal) applyVoiceTranscript(transcript);
  };
  recognizer.onerror = (event) => toast(`Voice input error: ${event.error}`, "error");
  recognizer.onend = () => {
    btn.disabled = false;
    btn.textContent = "🎤 Start speaking";
  };

  recognizer.start();
});

$("#btn-voice-typed").addEventListener("click", () => {
  const text = $("#voice-typed").value.trim();
  if (!text) { toast("Type something first", "error"); return; }
  if (!$("#voice-speaker").value) { toast("Create an account first", "error"); return; }
  $("#voice-transcript").textContent = `"${text}"`;
  $("#voice-note").textContent = "";
  applyVoiceTranscript(text);
});

$("#voice-typed").addEventListener("keydown", (event) => {
  if (event.key === "Enter") {
    event.preventDefault();
    $("#btn-voice-typed").click();
  }
});

async function applyVoiceTranscript(transcript) {
  const speakerId = $("#voice-speaker").value;
  const speaker = accounts.find((a) => a.id === speakerId);
  if (!speaker) return;

  // Every OTHER cash account is a candidate the utterance's names get
  // matched against — same "account is the contact" model the search box
  // above uses, just matched against everyone instead of a typed query.
  const contacts = accounts
    .filter((a) => !isPositionAccount(a) && a.id !== speakerId)
    .map((a) => ({ account_id: a.id, name: a.owner_id }));

  try {
    const parsed = await api("POST", "/bill-splits/parse-voice", {
      body: {
        utterance: transcript,
        speaker_account_id: speakerId,
        speaker_name: speaker.owner_id,
        contacts,
      },
    });
    $("#voice-note").textContent = parsed.note;

    if (parsed.payer_account_id) $("#split-payer").value = parsed.payer_account_id;
    if (parsed.total_minor) $("#split-total").value = parsed.total_minor;
    $("#split-narrative").value = transcript;

    for (const accountId of parsed.participant_account_ids) {
      const account = accounts.find((a) => a.id === accountId);
      if (account) splitParticipantNames[accountId] = account.owner_id;
    }
    renderSplitParticipants(accounts.filter((a) => !isPositionAccount(a)));

    toast("Draft filled in below — review before creating", "success");
  } catch (err) {
    toast(err.message, "error");
  }
}

// --- manual refresh buttons -------------------------------------------------

$$("[data-refresh]").forEach((btn) => {
  btn.addEventListener("click", async () => {
    const target = btn.dataset.refresh;
    try {
      if (target === "accounts") await loadAccounts();
      if (target === "payments") await loadPayments();
      if (target === "trading") await loadTradingData();
      if (target === "fraud") await loadFraud();
      if (target === "subscriptions") await loadSubscriptions();
      if (target === "split") await loadSplits();
      if (target === "groups") {
        await loadGroups();
        if (selectedGroupId) await openGroup(selectedGroupId);
      }
      toast("Refreshed", "success");
    } catch (err) {
      toast(err.message, "error");
    }
  });
});

// --- boot ---------------------------------------------------------------

async function boot() {
  await checkHealth();
  setInterval(checkHealth, 8000);
  try {
    // Accounts first and awaited alone: renderSplits() below looks up
    // account owner names from the `accounts` array synchronously, so it
    // needs to be populated before loadSplits() can run, not racing it
    // inside the same Promise.all.
    await loadAccounts();
    await Promise.all([
      loadPayments(), loadInstruments(),
      loadFraud(), loadSubscriptions(), loadSplits(), loadGroups(),
    ]);
  } catch (err) {
    toast(`Could not load initial data: ${err.message}`, "error");
  }
}

boot();
