import http from 'k6/http';
import exec from 'k6/execution';
import { Counter, Gauge, Trend } from 'k6/metrics';

const rate = Number(__ENV.RPS);
const warmup = Number(__ENV.WARMUP_SECONDS);
const duration = Number(__ENV.DURATION_SECONDS);
const timeout = Number(__ENV.CLIENT_TIMEOUT_MS);
const initialVus = Math.max(4, Math.ceil(rate * Number(__ENV.PREALLOCATE_SECONDS)));
const maxVus = Math.max(initialVus, Math.ceil(rate * (timeout / 1000 + 0.1)));
const origin = new Gauge('pr4_scenario_origin_ms');
const started = new Counter('pr4_started');
const outcomes = new Counter('pr4_outcome');
const latency = new Trend('pr4_success_ms', true);
const url = __ENV.TARGET;
const scenario = __ENV.WORKLOAD;

export const options = {
  systemTags: ['status', 'scenario', 'error_code'],
  scenarios: {
    requests: {
      executor: 'constant-arrival-rate',
      rate,
      timeUnit: '1s',
      duration: `${warmup + duration}s`,
      preAllocatedVUs: initialVus,
      maxVUs: maxVus,
      gracefulStop: `${timeout + 250}ms`,
    },
  },
};

export function setup() {
  const response = http.get(__ENV.HEALTH, { timeout: '500ms' });
  if (response.status !== 200 || (__ENV.EXPECT_VIRTUAL !== ''
      && response.json('virtual') !== (__ENV.EXPECT_VIRTUAL === 'true'))) {
    throw new Error(`Readiness/thread mode check failed: ${response.status} ${response.body}`);
  }
}

function correct(response) {
  if (response.status !== 200) return false;
  if (scenario === 'delay') return response.body === 'OK';
  try {
    const body = response.json();
    if (scenario === 'io') return body.scenario === 'io' && body.payload === 'OK';
    return body.scenario === 'cpu' && body.digest === __ENV.EXPECT_DIGEST
      && body.iterations === Number(__ENV.CPU_ITERATIONS);
  } catch (_) {
    return false;
  }
}

export default function () {
  const now = Date.now();
  const start = exec.scenario.startTime;
  const elapsed = now - start;
  if (exec.scenario.iterationInTest === 0) origin.add(start);
  const measured = elapsed >= warmup * 1000 && elapsed < (warmup + duration) * 1000;
  if (measured) started.add(1);
  const response = http.get(url, { timeout: `${timeout}ms`, redirects: 0 });
  if (!measured) return;
  const success = correct(response);
  let result = 'error';
  if (success) result = 'ok';
  else if (response.error_code === 1050) result = 'timeout';
  outcomes.add(1, { outcome: result });
  if (success) latency.add(response.timings.duration);
}
