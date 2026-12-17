import http from 'k6/http';
import { check } from 'k6';

const url = __ENV.TARGET_URL;
const region = __ENV.EXPECTED_REGION;
const rate = Number(__ENV.RPS);
const seconds = Number(__ENV.DURATION_SECONDS);
if (!url || !/^https?:\/\/[^\s]+$/.test(url) ||
    !['ap-southeast-1', 'ap-south-1', 'ap-northeast-1'].includes(region) ||
    !Number.isInteger(rate) || rate < 1 || rate > 200 ||
    !Number.isInteger(seconds) || seconds < 1 || seconds > 3600) {
  throw new Error('Set an approved regional TARGET_URL, EXPECTED_REGION, RPS (1–200) and DURATION_SECONDS (1–3600)');
}

export const options = {
  scenarios: {
    calibration: {
      executor: 'constant-arrival-rate',
      rate,
      timeUnit: '1s',
      duration: String(seconds) + 's',
      preAllocatedVUs: Math.min(rate, 30),
      maxVUs: 50,
      gracefulStop: '0s',
    },
  },
  thresholds: { checks: ['rate==1'], dropped_iterations: ['count==0'] },
};

export default function () {
  const response = http.get(url + '/work?seed=nt548-calibration&rounds=2048', {
    timeout: '2s', tags: { experiment: 'calibration', expected_region: region },
  });
  check(response, {
    'HTTP 200': (r) => r.status === 200,
    'regional calibration identity': (r) => {
      const body = r.status === 200 ? r.json() : {};
      return body.served_region === region && body.mode === 'calibration';
    },
  });
}

