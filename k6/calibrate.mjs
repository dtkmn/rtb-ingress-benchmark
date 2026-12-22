// Count completed POSTs independently of k6 before surge or sustained traffic.
import { execFileSync, spawn } from 'node:child_process';
import { once } from 'node:events';
import { accessSync, constants, readFileSync, statSync, writeFileSync } from 'node:fs';
import { createServer } from 'node:http';

const directory = process.argv[2];
if (!directory || process.argv.length !== 3) throw new Error('Usage: node k6/calibrate.mjs <directory|--print-generator>');
const rates = process.env.TRAFFIC_RATES;
const remote = 'BENCHMARK_K6_HOST' in process.env || 'BENCHMARK_TARGET_IP' in process.env;
const sustained = process.env.SUSTAINED_MINUTES;
const sustainedTrial = process.env.BENCHMARK_WORKLOAD === 'sustained-trial';
const goTrial = process.env.BENCHMARK_WORKLOAD === 'go-kafka-trial';
const awsSustained = process.env.BENCHMARK_AWS_SUSTAINED === '1';
if (process.env.BENCHMARK_AWS_GO_DIAGNOSTIC !== (awsSustained && goTrial ? '1' : undefined)) {
    throw new Error('The AWS Go diagnostic requires the dedicated Go trial and sustained transport');
}
if (awsSustained) {
    if (!remote || !(sustainedTrial || goTrial) || 'BENCHMARK_K6_BIN' in process.env
        || (!sustained && directory !== '--print-generator')) {
        throw new Error('Sustained calibration needs separate hosts, the sustained trial and no generator override');
    }
} else if ('BENCHMARK_AWS_SUSTAINED' in process.env || (remote && (sustained || sustainedTrial || goTrial))) {
    throw new Error('Sustained calibration on separate hosts requires BENCHMARK_AWS_SUSTAINED=1');
}
const transport = awsSustained ? 'k6/remote_sustained.py' : 'k6/remote.py';
if (sustained) {
    const rate = Number(process.env.RATE);
    if (rates || sustained !== '1' || process.env.DURATION !== '1m'
        || !Number.isInteger(rate) || rate < 3750 || rate > 25000 || (goTrial && rate !== 12500)
        || process.env.PREALLOCATED_VUS !== '400' || process.env.MAX_VUS !== '400') {
        throw new Error('Sustained calibration requires one minute at 125% load and 400 fixed VUs');
    }
}

// The matrix uses this same selection for the warm-ups and measured windows.
const installedPaths = remote
    ? ['/opt/homebrew/bin/python3', '/usr/local/bin/python3', '/usr/bin/python3', '/bin/python3']
    : ['/opt/homebrew/bin/k6', '/usr/local/bin/k6', '/usr/bin/k6', '/bin/k6'];
const requested = remote ? undefined : process.env.BENCHMARK_K6_BIN;
const generator = installedPaths.find(path => {
    if (requested && requested !== path) return false;
    try {
        accessSync(path, constants.X_OK);
        return statSync(path).isFile();
    } catch {
        return false;
    }
});
if (!generator) {
    throw new Error(remote ? 'Python 3 is required for the separate generator'
        : `Install k6 or set BENCHMARK_K6_BIN to an installed executable from: ${installedPaths.join(', ')}`);
}

const address = remote ? process.env.BENCHMARK_TARGET_IP : '127.0.0.1';
let requests = 0;
const server = createServer((req, res) => {
    req.resume();
    req.on('end', () => {
        if (req.method !== 'POST' || req.url !== '/bid-request') {
            res.writeHead(404).end();
            return;
        }
        requests++;
        res.writeHead(200).end();
    });
});

async function run(name, duration, rate, traffic) {
    const before = requests;
    const file = `${directory}/calibration-${name}`;
    const env = { ...process.env, BASE_URL: `http://${address}:${server.address().port}`,
        VUS: '', DURATION: duration, RATE: rate, TRAFFIC_RATES: traffic };
    if (name === 'warmup') delete env.SUSTAINED_MINUTES;
    const args = remote
        ? [transport, String(server.address().port), file + '.json']
        : ['run', '--address', '', '--summary-export', file + '.json', 'k6/load-test.js'];
    const child = spawn(generator, args, { env, timeout: remote ? 165_000 : 150_000 });
    let log = '';
    child.stdout.on('data', chunk => { log += chunk; });
    child.stderr.on('data', chunk => { log += chunk; });
    const [code] = await once(child, 'close');
    writeFileSync(file + '.log', log);
    writeFileSync(file + '.count', String(requests - before));
    if (code !== 0 || /level=(warning|error)|[1-9]\d* interrupted iterations/.test(log)) {
        throw new Error(`Calibration failed. See ${file}.log`);
    }
    const { metrics } = JSON.parse(readFileSync(file + '.json'));
    if (requests - before !== metrics.http_reqs.count) throw new Error('Calibration POST count mismatch');
    if (awsSustained && name === 'warmup') {
        // A clean constant-rate k6 warm-up can omit the zero drop counter.
        const { count, rate } = metrics.http_reqs;
        if (!Number.isSafeInteger(count) || count < 29700 || count > 30300
            || !Number.isFinite(rate) || rate < 2970 || rate > 3030
            || count / rate < 9.9 || count / rate > 10.1
            || metrics.vus_max.value !== 400 || metrics.iterations.count !== count
            || metrics.accepted_responses.count !== count || metrics.http_req_failed.value !== 0
            || (metrics.dropped_iterations && metrics.dropped_iterations.count !== 0)
            || (metrics.filtered_responses && metrics.filtered_responses.count !== 0)
            || [metrics.valid_responses, metrics.checks].some(m => m.passes !== count || m.fails !== 0)) {
            throw new Error('Sustained calibration warm-up failed');
        }
    }
}

if (remote && (awsSustained || directory !== '--print-generator')) {
    execFileSync(generator, [transport, '--check']);
}
if (directory === '--print-generator') {
    console.log(generator);
} else {
    server.listen(remote ? 8074 : 0, address);
    await once(server, 'listening');
    try {
        if (sustained) {
            await run('warmup', '10s', '3000', '');
            await run('run-01-summary', '1m', process.env.RATE, '');
        } else {
            await run('warmup', '10s', rates.split(',')[0], '');
            await run('run-01-summary', '90s', '0', rates);
        }
    } finally {
        server.close();
    }
}
