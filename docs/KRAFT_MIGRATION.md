# Kafka in KRaft mode

The [Compose stack](../docker-compose.yml) runs a single Kafka broker that also acts as its controller. It needs no ZooKeeper service. Containers use `kafka:29092` and the host uses `127.0.0.1:9092`.

## Check topic setup

The [topic setup script](../scripts/create-kafka-topics.sh) waits for the broker with `kafka-broker-api-versions`. The broker can become healthy before the topics appear. From the repository root, start the broker and check its topics.

```bash
docker compose up -d --wait kafka
docker compose exec -T kafka kafka-topics --bootstrap-server localhost:9092 --list
```

A manual stack uses `bids` and `bids-dlq` by default. If the topics are missing, check `docker compose logs kafka` for the bootstrap result. Automatic topic creation is disabled.

The standard benchmark uses `bids-strict-1` with one partition. Kafka cannot shrink an existing topic. If the partition count differs, choose a fresh Compose project to preserve the existing broker data.

## Choose a check

- For sample messages and the PostgreSQL row count, use the [full-stack smoke test](../QUICKSTART.md#automated-test).
- For timed receiver runs, [stop the manual stack](../QUICKSTART.md#clean-up) and follow the [standard benchmark instructions](../QUICKSTART.md#performance-testing).
