import http from 'k6/http';
import { check } from 'k6';

export const options = {
  vus: 1,
  iterations: 1,
  thresholds: { checks: ['rate==1'] },
};

export default function () {
  const [health, io, cpu, delay] = http.batch([
    'http://sut:8080/health', 'http://sut:8080/io',
    'http://sut:8080/cpu', 'http://emulator:8081/delay',
  ]);
  check(health, {
    'actual handler thread': r => r.status === 200
      && r.json('virtual') === (__ENV.EXPECT_VIRTUAL === 'true'),
  });
  check(io, {
    'io contract': r => r.status === 200 && r.json('scenario') === 'io' && r.json('payload') === 'OK',
  });
  check(cpu, {
    'CPU contract': r => r.status === 200 && r.json('scenario') === 'cpu'
      && r.json('digest') === __ENV.EXPECT_DIGEST
      && r.json('iterations') === Number(__ENV.CPU_ITERATIONS),
  });
  check(delay, {
    'external HTTP emulation': r => r.status === 200 && r.body === 'OK'
      && r.timings.duration >= Number(__ENV.DELAY_MS) * 0.9,
  });
}
