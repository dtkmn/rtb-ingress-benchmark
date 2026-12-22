package kafka

import (
	"context"
	"net"
	"sort"
	"sync"
	"time"

	kgo "github.com/segmentio/kafka-go"
	"github.com/segmentio/kafka-go/protocol/metadata"
	"github.com/segmentio/kafka-go/protocol/produce"
)

var latencyBoundsUS = [...]uint64{
	10, 25, 50, 75, 100, 150, 200, 250, 300, 400, 500, 600, 750, 1000, 1250,
	1500, 1750, 2000, 2500, 3000, 3500, 4000, 4500, 5000, 5500, 6000, 7500,
	10000, 12500, 15000, 20000, 25000, 30000, 35000, 40000, 45000, 50000,
	75000, 100000, 250000, 500000, 1000000, 5000000,
}

// Each sample increments one inclusive upper-bound bucket or the final overflow.
type latencyHistogram struct {
	BoundsUS [len(latencyBoundsUS)]uint64     `json:"bounds_us"`
	Counts   [len(latencyBoundsUS) + 1]uint64 `json:"counts"`
	SumNS    uint64                           `json:"sum_ns"`
}

func (h *latencyHistogram) add(elapsed time.Duration) {
	ns := uint64(elapsed)
	h.Counts[sort.Search(len(h.BoundsUS), func(i int) bool { return h.BoundsUS[i]*1000 >= ns })]++
	h.SumNS += ns
}

// All counts are process totals. Copying the arrays on read lets the runner
// subtract a settled warm-up snapshot without resetting any SDK counters.
type producerStats struct {
	BatchRecords [maxSDKBatchRecords + 1]uint64 `json:"batch_records"`
	QueueUS      latencyHistogram               `json:"queue_us"`
	AckUS        latencyHistogram               `json:"ack_us"`
	Invalid      uint64                         `json:"invalid"`
}

type queuedRecord struct {
	start time.Time
	data  any
}

// kafka-go's partition writer calls Produce, then Completion, synchronously
// for each batch. With one topic partition and no retries we can pair these
// without touching the wire records, consuming their reader or using bid IDs.
type diagnosticWriter struct {
	*kgo.Writer
	inner   kgo.RoundTripper
	topic   string
	mu      sync.Mutex
	stats   producerStats
	pending produceTiming
}

type produceTiming struct {
	start        time.Time
	elapsed      time.Duration
	offset       int64
	acknowledged bool
}

func instrumentWriter(writer *kgo.Writer, topic string) *diagnosticWriter {
	d := &diagnosticWriter{Writer: writer, inner: writer.Transport, topic: topic}
	d.stats.QueueUS.BoundsUS = latencyBoundsUS
	d.stats.AckUS.BoundsUS = latencyBoundsUS
	writer.Transport = d
	writer.Completion = d.complete
	return d
}

func (d *diagnosticWriter) snapshot() *producerStats {
	d.mu.Lock()
	defer d.mu.Unlock()
	stats := d.stats
	return &stats
}

func (d *diagnosticWriter) invalidate() {
	d.mu.Lock()
	d.stats.Invalid++
	d.mu.Unlock()
}

func (d *diagnosticWriter) WriteMessages(ctx context.Context, messages ...kgo.Message) error {
	// WriterData is local to kafka-go. The pre-send interval includes metadata
	// lookup, linger and waiting behind earlier batches in the writer.
	start := time.Now()
	for i := range messages {
		messages[i].WriterData = queuedRecord{start, messages[i].WriterData}
	}
	err := d.Writer.WriteMessages(ctx, messages...)
	if err != nil {
		d.invalidate() // immediate rejection, no Completion
	}
	return err
}

func (d *diagnosticWriter) RoundTrip(ctx context.Context, addr net.Addr, request kgo.Request) (kgo.Response, error) {
	req, producing := request.(*produce.Request)
	if !producing {
		reply, err := d.inner.RoundTrip(ctx, addr, request)
		if m, ok := reply.(*metadata.Response); ok {
			for _, topic := range m.Topics {
				if topic.Name == d.topic && len(topic.Partitions) != 1 {
					d.invalidate()
				}
			}
		}
		return reply, err
	}

	d.mu.Lock()
	if !d.pending.start.IsZero() {
		d.stats.Invalid++
	}
	start := time.Now()
	d.pending = produceTiming{start: start}
	d.mu.Unlock()
	// This includes the transport and broker response, not just broker time.
	reply, err := d.inner.RoundTrip(ctx, addr, request)
	elapsed := time.Since(start)
	d.mu.Lock()
	defer d.mu.Unlock()
	if res, ok := reply.(*produce.Response); ok && err == nil && d.pending.start == start &&
		req.Acks == 1 && len(req.Topics) == 1 && req.Topics[0].Topic == d.topic &&
		len(req.Topics[0].Partitions) == 1 && req.Topics[0].Partitions[0].Partition == 0 && len(res.Topics) == 1 &&
		res.Topics[0].Topic == d.topic && len(res.Topics[0].Partitions) == 1 {
		part := res.Topics[0].Partitions[0]
		d.pending.offset = part.BaseOffset
		d.pending.elapsed = elapsed
		d.pending.acknowledged = part.Partition == 0 && part.ErrorCode == 0 && len(part.RecordErrors) == 0
	}
	return reply, err
}

func (d *diagnosticWriter) complete(messages []kgo.Message, err error) {
	d.mu.Lock()
	batch := d.pending
	d.pending = produceTiming{}
	valid := err == nil && batch.acknowledged && len(messages) > 0 && len(messages) <= maxSDKBatchRecords
	for i := range messages {
		msg := &messages[i]
		timed, ok := msg.WriterData.(queuedRecord)
		valid = valid && ok && !timed.start.IsZero() && !timed.start.After(batch.start) &&
			msg.Topic == d.topic && msg.Partition == 0 && msg.Offset == batch.offset+int64(i)
	}
	if !valid {
		d.stats.Invalid++
	} else {
		d.stats.BatchRecords[len(messages)]++
		d.stats.AckUS.add(batch.elapsed)
		for i := range messages {
			d.stats.QueueUS.add(batch.start.Sub(messages[i].WriterData.(queuedRecord).start))
		}
	}
	d.mu.Unlock()

	// Record before settling ownership. Never hold the diagnostics lock while
	// calling into the pipeline, including on a failed or unpaired request.
	for i := range messages {
		if timed, ok := messages[i].WriterData.(queuedRecord); ok {
			messages[i].WriterData = timed.data
		}
	}
	completeWriterMessages(messages, err)
}
