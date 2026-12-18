// Run only before Level 4. Count completed POSTs independently of k6.
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { readFileSync, writeFileSync } from 'node:fs';
import { createServer } from 'node:http';

const directory = process.argv[2];
const rates = process.env.TRAFFIC_RATES;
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
    const env = { ...process.env, BASE_URL: `http://127.0.0.1:${server.address().port}`,
        VUS: '', DURATION: duration, RATE: rate, TRAFFIC_RATES: traffic };
    const child = spawn('k6', ['run', '--address', '', '--summary-export', file + '.json', 'k6/load-test.js'],
        { env, timeout: 150_000 });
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

server.listen(0, '127.0.0.1');
await once(server, 'listening');
try {
    await run('warmup', '10s', rates.split(',')[0], '');
    await run('run-01-summary', '90s', '0', rates);
} finally {
    server.close();
}
