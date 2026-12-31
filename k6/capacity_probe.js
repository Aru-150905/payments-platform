// A clean throughput/latency measurement of the payment-creation path,
// deliberately separate from m5_load_test.js.
//
// m5_load_test.js proves the rate limiter and auth rejection paths behave
// correctly — most of its request volume is 401s and 429s BY DESIGN, so its
// aggregate req/s and latency numbers describe "the limiter doing its job,"
// not "how fast can this system move money." This script answers the other
// question: with the per-key rate limit raised out of the way, what does
// the API + Postgres path itself sustain for authorize+capture?
//
// Run with:
//   RATE_LIMIT_MAX_REQUESTS=100000 uvicorn app.main:app --port 8000
//   k6 run k6/capacity_probe.js
//
// Raising the limiter is the whole point, not a workaround: this project
// enforces ONE static API key for every caller (ADR 0007 Decision 4), so at
// the configured default (60 req/min) the limiter — not the database, not
// the API process — is always what a multi-VU run would measure first.
// This script exists to get past that and see the next ceiling.

import http from "k6/http";
import { check } from "k6";
import { Counter } from "k6/metrics";

const API_URL = __ENV.API_URL || "http://localhost:8000";
const API_KEY = __ENV.API_KEY || "dev-local-key";

const authorizeErrors = new Counter("authorize_errors");
const captureErrors = new Counter("capture_errors");

export const options = {
  scenarios: {
    authorize_and_capture: {
      executor: "constant-vus",
      vus: 10,
      duration: "20s",
    },
  },
  thresholds: {
    authorize_errors: ["count==0"],
    capture_errors: ["count==0"],
  },
};

const headers = { "X-API-Key": API_KEY, "Content-Type": "application/json" };

function createAccount(allowNegative) {
  const resp = http.post(
    `${API_URL}/accounts`,
    JSON.stringify({
      owner_id: `probe-${__VU}-${__ITER}-${allowNegative ? "payer" : "payee"}`,
      name: "wallet",
      currency: "INR",
      allow_negative: allowNegative,
    }),
    { headers },
  );
  check(resp, { "account created (201)": (r) => r.status === 201 });
  return resp.json("id");
}

export default function () {
  const payer = createAccount(true);
  const payee = createAccount(false);

  const authResp = http.post(
    `${API_URL}/payments`,
    JSON.stringify({
      payer_account_id: payer,
      payee_account_id: payee,
      amount_minor: 5_000,
      currency: "INR",
    }),
    { headers: { ...headers, "Idempotency-Key": `probe-${__VU}-${__ITER}` } },
  );
  const authOk = check(authResp, { "authorized (201)": (r) => r.status === 201 });
  if (!authOk) {
    authorizeErrors.add(1);
    return;
  }

  const paymentId = authResp.json("id");
  const captureResp = http.post(`${API_URL}/payments/${paymentId}/capture`, null, { headers });
  const captureOk = check(captureResp, { "captured (200)": (r) => r.status === 200 });
  if (!captureOk) {
    captureErrors.add(1);
  }
}
