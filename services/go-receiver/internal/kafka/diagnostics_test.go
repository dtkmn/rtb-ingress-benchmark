package kafka

import (
	"context"
	"encoding/json"
	"errors"
	"net"
	"testing"
	"time"

	kgo "github.com/segmentio/kafka-go"
	"github.com/segmentio/kafka-go/protocol/metadata"
	"github.com/segmentio/kafka-go/protocol/produce"
	"github.com/stretchr/testify/assert"
)

func diagnosticConfig(t *testing.T) {
	t.Helper()
	oldConfig, oldWriter, oldPipeline := producerConfig, KafkaWriter, CurrentPipeline()
	t.Cleanup(func() {
		producerConfig, KafkaWriter = oldConfig, oldWriter
		setPipeline(oldPipeline)
	})
	t.Setenv("BENCHMARK_GO_KAFKA_DIAGNOSTICS", "1")
	t.Setenv("BENCHMARK_DELIVERY_MODE", "confirm")
	t.Setenv("BENCHMARK_KAFKA_TOPIC", "bids")
	t.Setenv("BENCHMARK_KAFKA_RETRIES", "0")
	t.Setenv("BENCHMARK_KAFKA_ACKS", "1")
	t.Setenv("BENCHMARK_CONFORMANCE", "0")
}

func TestDiagnosticConfig(t *testing.T) {
	diagnosticConfig(t)
	for key, value := range map[string]string{
		"BENCHMARK_GO_KAFKA_DIAGNOSTICS": "typo",
		"BENCHMARK_DELIVERY_MODE":        "enqueue",
		"BENCHMARK_KAFKA_ACKS":           "all",
		"BENCHMARK_KAFKA_RETRIES":        "1",
		"BENCHMARK_CONFORMANCE":          "1",
	} {
		t.Run(key, func(t *testing.T) {
			t.Setenv(key, value)
			assert.ErrorContains(t, InitKafkaProducer("unused:9092"), "BENCHMARK_GO_KAFKA_DIAGNOSTICS")
		})
	}
	t.Setenv("BENCHMARK_GO_KAFKA_DIAGNOSTICS", "")
	if err := InitKafkaProducer("unused:9092"); err != nil {
		t.Fatal(err)
	}
	p := CurrentPipeline()
	assert.NoError(t, p.Shutdown(context.Background()))
	encoded, err := json.Marshal(p.Snapshot())
	assert.NoError(t, err)
	assert.NotContains(t, string(encoded), "kafka_diagnostics")
	assert.IsType(t, &cancelTransport{}, KafkaWriter.(*kgo.Writer).Transport)
}

func TestDiagnosticWriterPairsRealBatchesAndSettlesReceipts(t *testing.T) {
	t.Run("baseline", func(t *testing.T) { checkCompletedBatches(t, "0", 1, time.Nanosecond) })
	t.Run("short linger", func(t *testing.T) { checkCompletedBatches(t, "1", 1, time.Millisecond) })
	t.Run("count limit", func(t *testing.T) { checkCompletedBatches(t, "5000", 2, 5*time.Second) })
}

func checkCompletedBatches(t *testing.T, linger string, size int, timeout time.Duration) {
	t.Helper()
	diagnosticConfig(t)
	t.Setenv("BENCHMARK_PIPELINE_MAX_RECORDS", "1024")
	if size == 2 {
		// Force count-based completion at two records independent of timer jitter.
		t.Setenv("BENCHMARK_PIPELINE_MAX_RECORDS", "2")
	}
	t.Setenv("BENCHMARK_KAFKA_LINGER_MS", linger)
	if err := InitKafkaProducer("unused:9092"); err != nil {
		t.Fatal(err)
	}
	p := CurrentPipeline()
	if p.diagnostics == nil {
		t.Fatal("missing diagnostic writer")
	}
	blocked := &blockedProduceTransport{started: make(chan struct{}), release: make(chan struct{})}
	p.diagnostics.inner = blocked // real Writer and Completion, no network I/O
	t.Cleanup(func() {
		blocked.unblock()
		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		defer cancel()
		assert.NoError(t, p.Shutdown(ctx))
	})
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	assert.Equal(t, timeout, p.diagnostics.BatchTimeout)
	if size == 1 {
		assert.Equal(t, 100, p.diagnostics.BatchSize)
	}
	before := p.Snapshot().KafkaDiagnostics
	for round := 1; round <= 2; round++ {
		receipts := make([]*Receipt, size)
		for i := range receipts {
			r, err := p.BeginCandidate(ctx).Commit(Record{Topic: "bids", Key: []byte("same-id"), Value: []byte("private")})
			if err != nil {
				t.Fatal(err)
			}
			receipts[i] = r
		}
		if round == 1 {
			select {
			case <-blocked.started:
			case <-ctx.Done():
				t.Fatal("no Produce request")
			}
			state := p.Snapshot()
			assert.EqualValues(t, size, state.Outstanding)
			assert.Equal(t, before, state.KafkaDiagnostics)
			blocked.unblock()
		}
		for _, r := range receipts {
			assert.NoError(t, r.Wait(ctx, time.Now().Add(time.Second)))
		}
		state := p.Snapshot()
		stats := state.KafkaDiagnostics
		assert.Zero(t, stats.Invalid)
		assert.EqualValues(t, round, stats.BatchRecords[size])
		assert.EqualValues(t, size*round, state.ClientSucceeded)
		assert.EqualValues(t, size*round, sumBuckets(stats.QueueUS))
		assert.EqualValues(t, round, sumBuckets(stats.AckUS))
		assert.Equal(t, stats, p.Snapshot().KafkaDiagnostics)
		encoded, err := json.Marshal(state)
		assert.NoError(t, err)
		assert.Contains(t, string(encoded), `"kafka_diagnostics":{"batch_records":[0,`)
		assert.NotContains(t, string(encoded), "private")
	}
	assert.Zero(t, before.BatchRecords[size], "later completions changed a past snapshot")
}

func sumBuckets(h latencyHistogram) uint64 {
	var total uint64
	for _, n := range h.Counts {
		total += n
	}
	return total
}

func TestDiagnosticQueueAndAckHaveIndependentBoundaries(t *testing.T) {
	d := instrumentWriter(&kgo.Writer{}, "bids")
	start := time.Now()
	d.pending = produceTiming{start: start, elapsed: 6 * time.Second, acknowledged: true}
	var messages []kgo.Message
	for i, wait := range []time.Duration{5 * time.Millisecond, 5*time.Millisecond + time.Nanosecond} {
		messages = append(messages, kgo.Message{Topic: "bids", Offset: int64(i), WriterData: queuedRecord{start.Add(-wait), func(error) {}}})
	}
	d.complete(messages, nil)
	s := d.snapshot()
	assert.Zero(t, s.Invalid)
	assert.EqualValues(t, 10000001, s.QueueUS.SumNS)
	assert.EqualValues(t, 6000000000, s.AckUS.SumNS)
	assert.EqualValues(t, 1, s.AckUS.Counts[len(latencyBoundsUS)])
	for i, bound := range latencyBoundsUS {
		if bound == 5000 {
			assert.EqualValues(t, 1, s.QueueUS.Counts[i])
			assert.EqualValues(t, 1, s.QueueUS.Counts[i+1])
			return
		}
	}
	t.Fatal("missing 5ms bucket")
}

type diagnosticTransport func(kgo.Request) (kgo.Response, error)

func (f diagnosticTransport) RoundTrip(_ context.Context, _ net.Addr, req kgo.Request) (kgo.Response, error) {
	return f(req)
}

func TestDiagnosticWriterRejectsInvalidPairingsWithoutLosingCallbacks(t *testing.T) {
	d := instrumentWriter(&kgo.Writer{}, "bids")
	d.inner = diagnosticTransport(func(req kgo.Request) (kgo.Response, error) {
		if _, meta := req.(*metadata.Request); meta {
			return &metadata.Response{Topics: []metadata.ResponseTopic{{Name: "bids", Partitions: make([]metadata.ResponsePartition, 2)}}}, nil
		}
		return &produce.Response{Topics: []produce.ResponseTopic{{Topic: "bids", Partitions: []produce.ResponsePartition{{ErrorCode: 7}}}}}, nil
	})
	ctx := context.Background()
	_, err := d.RoundTrip(ctx, nil, &metadata.Request{})
	assert.NoError(t, err)
	assert.EqualValues(t, 1, d.snapshot().Invalid)
	var outcomes []error
	complete := func(err error) {
		record := queuedRecord{time.Now().Add(-time.Second), func(e error) { outcomes = append(outcomes, e) }}
		d.complete([]kgo.Message{{Topic: "bids", WriterData: record}}, err)
	}
	complete(nil) // no matching Produce
	assert.EqualValues(t, 2, d.snapshot().Invalid)
	_, err = d.RoundTrip(ctx, nil, &produce.Request{Acks: 1, Topics: []produce.RequestTopic{{Topic: "bids", Partitions: []produce.RequestPartition{{}}}}})
	assert.NoError(t, err)
	failure := errors.New("broker error")
	complete(failure)
	assert.Equal(t, []error{nil, failure}, outcomes)
	s := d.snapshot()
	assert.EqualValues(t, 3, s.Invalid)
	assert.Zero(t, sumBuckets(s.AckUS))
	assert.Zero(t, sumBuckets(s.QueueUS))
	assert.Zero(t, s.BatchRecords[1])
}
