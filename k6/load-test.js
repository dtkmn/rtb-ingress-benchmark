import http from 'k6/http';
import exec from 'k6/execution';
import { check } from 'k6';
import { Counter, Gauge, Rate } from 'k6/metrics';

const ACCEPTED_RESPONSES = new Counter('accepted_responses');
const FILTERED_RESPONSES = new Counter('filtered_responses');
const VALID_RESPONSES = new Rate('valid_responses');

const BASE_URL = (__ENV.BASE_URL || 'http://localhost:8070').replace(/\/$/, '');
const TRAFFIC_RATES = __ENV.TRAFFIC_RATES || '';
const SUSTAINED_MINUTES = __ENV.SUSTAINED_MINUTES || '';
const AWS_H2O_ONLY = __ENV.BENCHMARK_AWS_H2O_ONLY;
const VUS = Number(__ENV.VUS || 50);
const DURATION = __ENV.DURATION || (TRAFFIC_RATES ? '90s' : '30s');
const RATE = Number(__ENV.RATE || 0);
const PREALLOCATED_VUS = Number(__ENV.PREALLOCATED_VUS || (TRAFFIC_RATES ? 400 : Math.max(VUS, RATE || VUS)));
const MAX_VUS = Number(__ENV.MAX_VUS || (TRAFFIC_RATES ? PREALLOCATED_VUS : Math.max(PREALLOCATED_VUS, VUS)));
const TRACK_STARTS = TRAFFIC_RATES || SUSTAINED_MINUTES;
const STARTS = TRACK_STARTS && new Counter('traffic_starts');
const START_TIME = TRACK_STARTS && new Gauge('traffic_start_ms');
const UNAVAILABLE = TRACK_STARTS && new Counter('http_503');
const LMT_PERCENT = Number(__ENV.LMT_PERCENT || 0);
const BLOCKED_IP_PERCENT = Number(__ENV.BLOCKED_IP_PERCENT || 0);

const DOMAINS = ['espn.com', 'cnn.com', 'nytimes.com', 'reddit.com'];
const USER_AGENTS = [
    'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X)',
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0)',
    'Mozilla/5.0 (Linux; Android 14)',
];

function variablePhases() {
    if (!TRAFFIC_RATES) return [];
    const rates = TRAFFIC_RATES.split(',');
    if (rates.length !== 6 || !rates.every(rate => /^[1-9]\d{0,8}$/.test(rate))) {
        throw new Error('TRAFFIC_RATES requires six comma-separated positive integer rates');
    }
    if (__ENV.VUS || (__ENV.RATE || '0') !== '0' || DURATION !== '90s') {
        throw new Error('TRAFFIC_RATES uses 90s. Leave VUS and RATE unset');
    }
    if (![__ENV.PREALLOCATED_VUS, __ENV.MAX_VUS].every(v => !v || /^[1-9]\d{0,8}$/.test(v)) ||
        MAX_VUS < PREALLOCATED_VUS) {
        throw new Error('Require positive integer PREALLOCATED_VUS <= MAX_VUS');
    }
    // Start at the first rate. Give each subsequent target a full 10s at that rate.
    const phases = [];
    let endMs = 0;
    function add(seconds, target) {
        endMs += seconds * 1000;
        phases.push({ endMs, tag: `${phases.length + 1}_${target}`, duration: `${seconds}s`, target });
    }
    add(15, Number(rates[0]));
    for (const rate of rates.slice(1)) {
        add(5, Number(rate));
        add(10, Number(rate));
    }
    return phases;
}

const PHASES = variablePhases();

function sustainedTarget() {
    if (__ENV.BENCHMARK_AWS_SUSTAINED === undefined) {
        return AWS_H2O_ONLY === undefined && /^http:\/\/(localhost|127\.0\.0\.1):\d+$/.test(BASE_URL);
    }
    const ip = __ENV.BENCHMARK_TARGET_IP || '';
    const octets = ip.split('.').map(Number);
    if (__ENV.BENCHMARK_AWS_SUSTAINED !== '1' || octets.length !== 4 || octets.join('.') !== ip
        || !octets.every(n => Number.isInteger(n) && n >= 0 && n <= 255)) return false;
    const [a, b] = octets;
    if (!(a === 10 || (a === 172 && b >= 16 && b <= 31) || (a === 192 && b === 168))) return false;
    if (AWS_H2O_ONLY !== undefined) {
        if (AWS_H2O_ONLY !== '1' || __ENV.BENCHMARK_AWS_GO_DIAGNOSTIC !== undefined) return false;
        if (SUSTAINED_MINUTES === '1') return BASE_URL === `http://${ip}:8074` && [3750, 10000].includes(RATE);
        if (SUSTAINED_MINUTES === '3') return BASE_URL === `http://${ip}:8079` && RATE === 8000;
        return !SUSTAINED_MINUTES && (BASE_URL === `http://${ip}:8074` || BASE_URL === `http://${ip}:8079`);
    }
    const ports = SUSTAINED_MINUTES === '1' ? [8074] : [8070, 8071, 8072, 8073, 8075, 8076, 8077];
    if (!SUSTAINED_MINUTES) ports.push(8074); // Both calibration and receiver warm-ups.
    return ports.some(port => BASE_URL === `http://${ip}:${port}`);
}

function buildOptions() {
    const base = {
        summaryTrendStats: ['avg', 'min', 'med', 'p(90)', 'p(95)', 'p(99)', 'max'],
        thresholds: {
            checks: ['rate>0.99'],
            http_req_failed: ['rate<0.01'],
            valid_responses: ['rate>0.99'],
        },
    };

    if (SUSTAINED_MINUTES || __ENV.BENCHMARK_AWS_SUSTAINED !== undefined || AWS_H2O_ONLY !== undefined) {
        if (!sustainedTarget() || TRAFFIC_RATES || __ENV.VUS || PREALLOCATED_VUS !== 400 || MAX_VUS !== 400
            || LMT_PERCENT !== 0 || BLOCKED_IP_PERCENT !== 0
            || (!SUSTAINED_MINUTES && (DURATION !== '10s' || RATE !== 3000))) {
            throw new Error('Sustained traffic requires an approved target and unfiltered arrivals with 400 fixed VUs');
        }
        base.maxRedirects = 0;
    }
    if (SUSTAINED_MINUTES) {
        const supported = (SUSTAINED_MINUTES === '1' && [3750, 10000, 12500].includes(RATE))
            || (SUSTAINED_MINUTES === '3' && [8000, 10000].includes(RATE));
        if (!supported || DURATION !== SUSTAINED_MINUTES + 'm') {
            throw new Error('Sustained traffic requires a supported duration and rate');
        }
        base.thresholds.valid_responses = ['rate==1'];
        base.thresholds.filtered_responses = ['count==0'];
        base.thresholds.dropped_iterations = ['count==0'];
        for (let i = 1; i <= Number(SUSTAINED_MINUTES); i++) {
            const tag = `{minute:${i}_${RATE}}`;
            base.thresholds['traffic_starts' + tag] = ['count>0'];
            for (const metric of ['traffic_start_ms', 'valid_responses', 'accepted_responses', 'http_503', 'http_req_duration']) {
                base.thresholds[metric + tag] = [];
            }
        }
    }

    if (TRAFFIC_RATES) {
        base.thresholds.valid_responses = ['rate==1'];
        base.thresholds.dropped_iterations = ['count==0'];
        // Declare the tagged series so k6 includes them in --summary-export.
        for (const phase of PHASES) {
            const tag = `{phase:${phase.tag}}`;
            base.thresholds['traffic_starts' + tag] = ['count>0'];
            for (const metric of ['valid_responses', 'accepted_responses', 'http_503', 'http_req_duration']) {
                base.thresholds[metric + tag] = [];
            }
        }
        base.scenarios = {
            receiver: {
                executor: 'ramping-arrival-rate',
                startRate: PHASES[0].target,
                timeUnit: '1s',
                stages: PHASES.map(({ duration, target }) => ({ duration, target })),
                preAllocatedVUs: PREALLOCATED_VUS,
                maxVUs: MAX_VUS,
            },
        };
        return base;
    }

    if (RATE > 0) {
        return {
            ...base,
            scenarios: {
                receiver: {
                    executor: 'constant-arrival-rate',
                    rate: RATE,
                    timeUnit: '1s',
                    duration: DURATION,
                    preAllocatedVUs: PREALLOCATED_VUS,
                    maxVUs: MAX_VUS,
                },
            },
        };
    }

    return {
        ...base,
        vus: VUS,
        duration: DURATION,
    };
}

export const options = buildOptions();

function trafficClass() {
    return ((__VU * 997) + __ITER) % 100;
}

function buildPayload() {
    const profile = trafficClass();
    const domain = DOMAINS[(__VU + __ITER) % DOMAINS.length];
    const userAgent = USER_AGENTS[(__VU + __ITER) % USER_AGENTS.length];

    let lmt = 0;
    let ip = `1.2.${(__VU % 250) + 1}.${(__ITER % 250) + 1}`;

    if (profile < LMT_PERCENT) {
        lmt = 1;
    } else if (profile < LMT_PERCENT + BLOCKED_IP_PERCENT) {
        ip = `10.10.${(__VU % 250) + 1}.${(__ITER % 250) + 1}`;
    }

    return JSON.stringify({
        id: `req-${__VU}-${__ITER}`,
        site: { id: `site-${__VU % 10}`, domain },
        device: { ip, ua: userAgent, lmt },
    });
}

export default function () {
    if (SUSTAINED_MINUTES) {
        if (exec.scenario.executor !== 'constant-arrival-rate') {
            exec.test.abort('Sustained traffic requires constant-arrival-rate. Remove k6 scenario overrides');
        }
        // Set the tag before dispatch so a late response stays in its original minute.
        const elapsed = Date.now() - exec.scenario.startTime;
        const minute = Math.min(Math.floor(elapsed / 60000) + 1, Number(SUSTAINED_MINUTES));
        exec.vu.metrics.tags.minute = `${minute}_${RATE}`;
        START_TIME.add(elapsed);
        STARTS.add(1);
    } else if (TRAFFIC_RATES) {
        if (exec.scenario.executor !== 'ramping-arrival-rate') {
            exec.test.abort('TRAFFIC_RATES requires ramping-arrival-rate. Remove k6 scenario overrides');
        }
        // Attribute a slow response to the phase in which the request started.
        const elapsed = Date.now() - exec.scenario.startTime;
        // The gauge exports the earliest and latest starts without retaining a time series.
        START_TIME.add(elapsed);
        const phase = PHASES.find(p => elapsed < p.endMs) || PHASES[PHASES.length - 1];
        exec.vu.metrics.tags.phase = phase.tag;
        STARTS.add(1);
    }
    const res = http.post(`${BASE_URL}/bid-request`, buildPayload(), {
        headers: { 'Content-Type': 'application/json' },
        tags: { target: BASE_URL },
    });

    const isValid = res.status === 200 || res.status === 204;
    VALID_RESPONSES.add(isValid);
    if (res.status === 200) {
        ACCEPTED_RESPONSES.add(1);
    } else if (res.status === 204) {
        FILTERED_RESPONSES.add(1);
    } else if (TRACK_STARTS && res.status === 503) {
        UNAVAILABLE.add(1);
    }

    check(res, {
        'is legitimate response (200 or 204)': () => isValid,
    });
}
