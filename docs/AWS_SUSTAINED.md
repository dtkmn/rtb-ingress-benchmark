# Experimental sustained load on AWS

Run each receiver once at **8,000 requests/s for three minutes**. HTTP p99 must stay at or below 5 ms in every minute while waiting for Kafka confirmation. The campaign covers Quarkus JVM, Quarkus Native, Go, Rust, Python FastAPI, Spring WebFlux and Node.js Fastify. One host runs k6 with 400 fixed virtual users. The second runs the counting responder during calibration and then Kafka with one receiver at a time during a campaign. The hosts communicate over private IPv4 in one Availability Zone.

The [traffic surge benchmark](AWS_LEVEL4.md) has its own launcher and results. The [local sustained benchmark](../README.md#sustained-load-at-5-ms-p99) keeps k6 on the same machine as the receiver. Keep the three sets of measurements separate.

## Preview offline

From the repository root, run the launcher without arguments. This preview needs neither credentials nor network access.

```bash
python3 scripts/run-aws-sustained.py
```

## Before using paid resources

Each run option launches a fresh pair of On-Demand `m7i.2xlarge` instances in `us-east-1`, two public IPv4 addresses and 120 GiB of encrypted gp3 storage. Check the [AWS prerequisites](AWS_LEVEL4.md#before-you-start) and current prices before starting. Use a clean checkout of a public commit containing the sustained launcher. Each host fetches that commit directly.

Keep the controlling machine awake, its connection stable and its credentials valid through setup, execution, evidence transfer and cleanup. The target execution limit is 10 minutes for calibration alone, 45 minutes for C + H2O, 90 minutes for the Go diagnostic and 120 minutes for the seven-receiver campaign. If the time limit expires, the launcher reports `HOLD` and attempts cleanup. Allow extra time for setup and cleanup. The limits do not cap charges.

## Check the generator first

This command incurs charges. It runs only the counting responder and k6, then collects evidence and cleans up. It never starts a receiver campaign.

```bash
python3 scripts/run-aws-sustained.py --run-calibration
```

The warm-up runs for 10 seconds at 3,000 requests/s. The measured minute runs at 3,750 requests/s. Require matching independent counts, no errors or dropped starts and measured p99 at or below 5 ms. A pass covers the initial load check only. It gives no receiver capacity estimate.

## Run C + H2O only

This paid option launches one C + H2O trial. It includes the initial 3,750 requests/s check, so a separate calibration run is optional.

```bash
python3 scripts/run-aws-sustained.py --run-h2o-only
```

After image conformance, k6 checks the private route at 10,000 requests/s on port 8074. It then runs two 10-second warm-ups and measures C + H2O on port 8079 at **8,000 requests/s for three minutes**. Both calibration windows include a 10-second warm-up. Scheduled traffic totals 5 minutes 40 seconds.

The [sustained scoring rules](BENCHMARK_CONTRACT.md#sustained-load) apply with 400 fixed VUs, Kafka confirmation and a 5 ms HTTP p99 limit in each minute. The `h2o-only` report in `campaign.json` covers just this receiver. A `RECEIVER_HOLD` produces `PARTIAL` and a nonzero exit.

## Compare Kafka linger for Go only

The separate `--run-go-diagnostic` option incurs charges. It uses the [Go producer diagnostics](BENCHMARK_CONTRACT.md#local-go-producer-diagnostics) with a dedicated k6 host. The ordinary campaign leaves these measurements disabled.

```bash
python3 scripts/run-aws-sustained.py --run-go-diagnostic
```

The generator checks the private route at 12,500 requests/s before building Go and again before each trial. It uses port 8074 for calibration and 8072 for Go. Four fresh Go and Kafka trials each run for three minutes at 10,000 requests/s. They request 0, 1, 1 and 0 ms linger in order. The 100-record cap, 128 KiB batch limit, 400 fixed VUs and 5 ms HTTP p99 limit per minute stay fixed.

Open `comparison.json` for the two paired differences and each trial's batch sizes, producer wait, acknowledgement times and HTTP completion rate. A completed run can report `FAIL` if a minute exceeded 5 ms. Dropped starts, failed calibration or unreliable measurements cause `HOLD` and stop the sequence. Inspect the archived observations in that case. These results describe instrumented Go at one offered rate.

## Run the seven-receiver campaign

This separate command incurs charges for a new pair of hosts. It repeats the initial check before building receivers.

```bash
python3 scripts/run-aws-sustained.py --run-campaign
```

The campaign follows the [sustained schedule and scoring rules](BENCHMARK_CONTRACT.md#sustained-load). The seven measurements take 21 minutes. Including the initial route check, calibration and warm-ups, scheduled traffic takes 32 minutes 40 seconds. After each conformance check, k6 qualifies the private route at 10,000 requests/s before measuring the receiver. The generator reaches the counting responder on port 8074 and the selected receiver on its assigned port in 8070–8073 or 8075–8077. Control requests stay on loopback.

## Read results and verify cleanup

Keep the printed run ID. Each run has its own directory under `~/.local/state/rtb-ingress-benchmark/aws-sustained/`. Check `runner.log` for progress. After verifying the downloaded evidence, the launcher writes `result.json` with the initial calibration and final status. For a campaign, `campaign.json` contains the trial order and individual outcomes. The private `evidence.tar.gz` archive includes per-trial reports, minute latencies, CPU and memory samples and any failed observations collected before transfer. Keep the archive and `aws.json` private. The launcher does not update the dashboard.

A `COMPLETE` campaign can include both `PASS` and `FAIL`. A `RECEIVER_HOLD` leaves that receiver unscored and keeps the others on schedule. The launcher verifies the remaining evidence before saving a `PARTIAL` result and exiting nonzero. A shared failure such as a failed calibration stops the campaign with `HOLD`. Check the archived trial and calibration logs before retrying. The receiver and Kafka share the target host. One pass describes their performance at this rate and cannot establish maximum capacity.

The launcher attempts cleanup on exit. If cleanup is unconfirmed, restore access to the same AWS account and use the same local run record. Replace `RUN_ID` with the printed sustained run ID.

```bash
python3 scripts/run-aws-sustained.py --cleanup RUN_ID
```

The guests schedule shutdown at startup after 70 minutes for calibration, 105 minutes for C + H2O, 150 minutes for the Go diagnostic or 180 minutes for the seven-receiver campaign. This fallback depends on successful startup and does not remove security groups. If the record is lost or cleanup fails, verify the matching `Purpose=RTBSustained` and `RunId=<run-id>` tags in `us-east-1`. Check that both instances terminated and their root volumes and temporary security groups are gone. Charges can continue while resources remain.
