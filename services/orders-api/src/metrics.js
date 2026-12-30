// Prometheus counters with the same labels as the workload API, so one canary query fits both.
const BUCKETS = [0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5];
const REQUESTS = 'orders_api_http_requests_total';
const DURATION = 'orders_api_http_request_duration_seconds';

export class Metrics {
  #requests = new Map();
  #durations = new Map();

  observe(route, status, seconds) {
    const key = `route="${route}",status_class="${Math.floor(status / 100)}xx"`;
    this.#requests.set(key, (this.#requests.get(key) ?? 0) + 1);
    const entry = this.#durations.get(route) ?? { buckets: BUCKETS.map(() => 0), sum: 0, count: 0 };
    BUCKETS.forEach((limit, index) => { if (seconds <= limit) entry.buckets[index] += 1; });
    entry.sum += seconds;
    entry.count += 1;
    this.#durations.set(route, entry);
  }

  render() {
    const lines = [`# TYPE ${REQUESTS} counter`];
    for (const [labels, count] of this.#requests) lines.push(`${REQUESTS}{${labels}} ${count}`);
    lines.push(`# TYPE ${DURATION} histogram`);
    for (const [route, { buckets, sum, count }] of this.#durations) {
      BUCKETS.forEach((limit, index) => lines.push(`${DURATION}_bucket{route="${route}",le="${limit}"} ${buckets[index]}`));
      lines.push(`${DURATION}_bucket{route="${route}",le="+Inf"} ${count}`);
      lines.push(`${DURATION}_sum{route="${route}"} ${sum}`, `${DURATION}_count{route="${route}"} ${count}`);
    }
    return `${lines.join('\n')}\n`;
  }
}
