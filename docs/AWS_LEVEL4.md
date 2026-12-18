# Run the traffic surge benchmark on AWS

One EC2 host runs k6. A second host runs Kafka and one receiver at a time. Both use the same public Git commit and the same Availability Zone in `us-east-1`. Use [local setup](../QUICKSTART.md#performance-testing) for a quick check without AWS charges.

## Before you start

1. Use a clean checkout of a commit available in the [public repository](https://github.com/dtkmn/rtb-ingress-benchmark). Install Python 3.10+, Git, OpenSSH (`ssh` and `ssh-keygen`) and AWS CLI v2 on macOS or Linux. The launcher installs Docker and k6 on EC2.
2. Select an AWS profile and check the account with `aws sts get-caller-identity`. Keep credentials valid for at least two hours. Allow EC2 to describe images, subnets, instances, volumes and security groups, get console output, launch and terminate instances, create tags, create and delete security groups and authorize ingress.
3. Check for a default VPC with a public default subnet, an internet gateway, two free IPs and quota for 16 On-Demand Standard vCPUs. Allow outbound HTTPS and SSH from your machine. Keep it awake with a stable public IPv4.

## Run

From the repository root, run this command to start **paid resources**. Omit `--run` for an offline preview.

```bash
python3 scripts/run-aws-level4.py --run
```

The launcher detects your IPv4 with [AWS Check IP](https://checkip.amazonaws.com/) and allows SSH to the target only from that address. Only the target can SSH to the generator. Only the generator can reach the target's benchmark ports over the network. Both guests use temporary keys and fetch the public revision directly. Your AWS credentials stay on your machine.

The launcher calibrates k6, checks the receiver images, then runs two warm-ups and three 90-second measurements per receiver. The [traffic surge benchmark](BENCHMARK_CONTRACT.md#traffic-surge-benchmark) uses Kafka confirm mode and requests zero linger. The target rate rises from 3,000 to 4,500 requests/s and returns to 3,000.

## Estimate the cost

Budget **US$0.83 for an hour** or **US$1.24 for 90 minutes** if both hosts run for that long. These examples exclude taxes, chargeable data transfer and discounts. Prices and build times vary.

| Northern Virginia resource | Approximate cost per hour |
| --- | ---: |
| Two [Linux On-Demand m7i.2xlarge instances](https://aws.amazon.com/ec2/pricing/on-demand/) at $0.4032 each | $0.8064 |
| Two [public IPv4 addresses](https://aws.amazon.com/vpc/pricing/) | $0.0100 |
| 100 + 20 GiB of [encrypted gp3 storage](https://aws.amazon.com/ebs/pricing/) at $0.08/GiB-month | $0.0133 |

## Read results and check cleanup

Keep the printed run ID. Open `results/aws-level4-<run-id>/matrix.log` for progress. On success, compare p95 and p99 latency before, during and after the surge in `traffic.csv`. Check `runs.csv` and `run-meta.txt` for the measured windows and settings. Keep `aws.json` and `evidence.tar.gz` private. A nonzero exit means the run or cleanup needs attention. Incomplete runs can have partial evidence.

On success, failure, Ctrl+C or termination, the launcher requests instance termination, checks for volume removal and deletes its temporary security groups. Wait for confirmation. Each guest also schedules shutdown at startup after two hours, with EC2 set to terminate on shutdown. This fallback depends on successful boot and cannot remove security groups.

If your machine disconnects, credentials expire or cleanup is unconfirmed, restore access and retry from the same checkout and AWS account. Replace `RUN_ID` with the printed ID.

```bash
python3 scripts/run-aws-level4.py --cleanup RUN_ID
```

If the record is missing or cleanup still fails, check EC2 in `us-east-1` for **both** tags `Purpose=RTBLevel4` and `RunId=<run-id>`. Verify ownership before terminating remaining instances. Check that their root volumes disappeared and remove only the matching unused security groups. Charges can continue until resources are released.
