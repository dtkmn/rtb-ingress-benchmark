# Experimental sustained load on AWS

Use this profile to find the sustained request rate at which Quarkus JVM, Quarkus Native, Go and Rust first miss a 5 ms HTTP p99 while waiting for Kafka confirmation. One host runs k6 with 400 fixed virtual users. The second runs the counting responder during calibration and then Kafka with one receiver at a time during a campaign. The hosts communicate over private IPv4 in one Availability Zone.

The [traffic surge benchmark](AWS_LEVEL4.md) has its own launcher and results. The [local sustained benchmark](../README.md#sustained-load-at-5-ms-p99) keeps k6 on the same machine as the receiver. Keep the three sets of measurements separate.

## Preview offline

From the repository root, run the launcher without arguments. This preview needs neither credentials nor network access.

```bash
python3 scripts/run-aws-sustained.py
```

## Before using paid resources

Both execution options launch a fresh pair of On-Demand `m7i.2xlarge` instances in `us-east-1`, two public IPv4 addresses and 120 GiB of encrypted gp3 storage. Check the [AWS prerequisites](AWS_LEVEL4.md#before-you-start) and current prices before starting. Use a clean checkout of a public commit containing the sustained launcher. Each host fetches that commit directly.

Keep the controlling machine awake, its connection stable and its credentials valid through setup, execution, evidence transfer and cleanup. The target execution limit is 10 minutes for calibration alone and **15 hours for a full campaign**. Allow extra time for setup and cleanup. The limits do not cap charges.

## Check the generator first

This command incurs charges. It runs only the counting responder and k6, then collects evidence and cleans up. It never starts a receiver campaign.

```bash
python3 scripts/run-aws-sustained.py --run-calibration
```

The warm-up runs for 10 seconds at 3,000 requests/s. The measured minute runs at 3,750 requests/s. Require matching independent counts, no errors or dropped starts and measured p99 at or below 5 ms. A pass covers the initial load check only. It gives no receiver capacity estimate.

## Run the four-receiver campaign

This separate command incurs charges for a new pair of hosts. It repeats the initial check before building receivers.

```bash
python3 scripts/run-aws-sustained.py --run-campaign
```

The campaign follows the [sustained schedule and scoring rules](BENCHMARK_CONTRACT.md#sustained-load). After checking conformance and before each receiver trial, k6 runs a fresh calibration at 125% of that trial's rate over the private network. The target exposes the counting responder on port 8074 and the selected receiver on its assigned port in 8070–8073 to the generator. Control requests stay on loopback.

## Read results and verify cleanup

Keep the printed run ID. Each run has its own directory under `~/.local/state/rtb-ingress-benchmark/aws-sustained/`. Check `runner.log` for progress. After verifying the downloaded evidence, the launcher writes `result.json` with the initial calibration and final status. For a campaign, `campaign.json` contains the trial order and bounds. The private `evidence.tar.gz` archive includes per-trial reports, minute latencies, CPU and memory samples and any failed observations collected before transfer. Keep the archive and `aws.json` private. The launcher does not update the dashboard.

Treat a failed command, missing evidence or `HOLD` as an incomplete qualification. Check the last trial and calibration logs before retrying. The generator has its own machine, but the receiver and Kafka still share the target. Attribute bounds to that setup.

The launcher attempts cleanup on exit. If cleanup is unconfirmed, restore access to the same AWS account and use the same local run record. Replace `RUN_ID` with the printed sustained run ID.

```bash
python3 scripts/run-aws-sustained.py --cleanup RUN_ID
```

The guests schedule shutdown at startup after 70 minutes for calibration or 16 hours for a campaign. This fallback depends on successful startup and does not remove security groups. If the record is lost or cleanup fails, verify the matching `Purpose=RTBSustained` and `RunId=<run-id>` tags in `us-east-1`. Check that both instances terminated and their root volumes and temporary security groups are gone. Charges can continue while resources remain.
