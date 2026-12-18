// Run only before Level 4. Count completed POSTs independently of k6.
import { execFileSync, spawn } from 'node:child_process';
import { once } from 'node:events';
import { accessSync, constants, readFileSync, statSync, writeFileSync } from 'node:fs';
import { createServer } from 'node:http';

const directory = process.argv[2];
if (!directory || process.argv.length !== 3) throw new Error('Usage: node k6/calibrate.mjs <directory|--print-generator>');
const rates = process.env.TRAFFIC_RATES;
const remote = 'BENCHMARK_K6_HOST' in process.env || 'BENCHMARK_TARGET_IP' in process.env;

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
    const args = remote
        ? ['k6/remote.py', String(server.address().port), file + '.json']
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
}

if (directory === '--print-generator') {
    console.log(generator);
} else {
    if (remote) execFileSync(generator, ['k6/remote.py', '--check']);
    server.listen(remote ? 8074 : 0, address);
    await once(server, 'listening');
    try {
        await run('warmup', '10s', rates.split(',')[0], '');
        await run('run-01-summary', '90s', '0', rates);
    } finally {
        server.close();
    }
}
