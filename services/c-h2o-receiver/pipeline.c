#include "pipeline.h"
#include <h2o/version.h>
#include <librdkafka/rdkafka.h>
#include <openssl/evp.h>
#include <yyjson.h>

#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/eventfd.h>
#include <time.h>
#include <unistd.h>

enum delivery mode;
const char *conformance_token;

typedef yyjson_mut_doc doc;
typedef yyjson_mut_val json;

static rd_kafka_t *producer;
static const char *topic, *delivery;
static uint64_t max_records, max_bytes, max_preparations, response_ms, drain_ms;
static uint64_t drain_deadline;
static const char *drain_result = "open";
static bool stopped;

enum rejection { SERIALIZATION, UNAVAILABLE, REFUSED, FULL, EXPIRED, DRAINING };
static const char *const reasons[] = {
    "serialization", "unavailable", "admission_failed", "capacity", "deadline", "draining"
};
static struct {
    uint64_t admission_candidates, admitted, admission_rejected, admission_undecided;
    uint64_t client_succeeded, client_failed, abandoned_unknown, outstanding, outstanding_bytes;
    uint64_t preparation_count, preparation_rejected, deadline_observations;
    uint64_t rejected[sizeof reasons / sizeof *reasons], codes[600];
} counts;

/* An immutable key followed by its value. Only the loop touches this list.
 * The SDK receives an attempt number, never a possibly stale request pointer. */
typedef struct record {
    struct record *next;
    void *request;
    uintptr_t attempt;
    uint64_t deadline;
    size_t key_len, value_len;
    bool setup;
    char bytes[];
} record;
static record *outstanding;

/* Only the explicitly enabled, authenticated fault transport keeps a trace. */
static struct {
    char name[96];
    doc *trace;
    json *events, *records, *drain;
    record *pending;
    uintptr_t completed;
    char *source;
    size_t source_len;
    unsigned permits;
    bool deadline_elapsed;
} *fixture;

uint64_t monotonic_ms(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000 + ts.tv_nsec / 1000000;
}

static const char *env(const char *name, const char *fallback) {
    const char *s = getenv(name);
    return s ? s : fallback;
}

static long number(const char *name, long fallback, long minimum) {
    const char *raw = getenv(name);
    if (!raw) return fallback;
    char *end;
    long value = strtol(raw, &end, 10);
    if (!*raw || *end || value < minimum || value > INT_MAX) {
        fprintf(stderr, "Invalid %s\n", name);
        exit(EXIT_FAILURE);
    }
    return value;
}

static bool fault(const char *name) {
    return fixture && !strcmp(fixture->name, name);
}

static void event(const char *name, const record *r) {
    if (!fixture || !fixture->events || (r && r->setup)) return;
    size_t sequence = yyjson_mut_arr_size(fixture->events) + 1;
    if (sequence > 64) return;
    doc *d = fixture->trace;
    json *e = yyjson_mut_arr_add_obj(d, fixture->events);
    yyjson_mut_obj_add_uint(d, e, "sequence", sequence);
    yyjson_mut_obj_add_str(d, e, "name", name);
    if (r) yyjson_mut_obj_add_strncpy(d, e, "key", r->bytes, r->key_len);
}

static void base64(doc *d, json *obj, const char *name, const char *s, size_t n) {
    unsigned char *buf = malloc(4 * ((n + 2) / 3) + 1);
    if (!buf) return;
    EVP_EncodeBlock(buf, (const unsigned char *)s, (int)n);
    yyjson_mut_obj_add_strcpy(d, obj, name, (char *)buf);
    free(buf);
}

static void capture(record *r) {
    if (r->setup || !fixture->records || yyjson_mut_arr_size(fixture->records) >= 4) return;
    doc *d = fixture->trace;
    json *obj = yyjson_mut_arr_add_obj(d, fixture->records);
    yyjson_mut_obj_add_str(d, obj, "topic", topic);
    base64(d, obj, "key_base64", r->bytes, r->key_len);
    base64(d, obj, "value_base64", r->bytes + r->key_len, r->value_len);
}

bool prep_acquire(void) {
    if (drain_deadline || counts.preparation_count >= max_preparations) {
        counts.preparation_rejected++;
        return false;
    }
    counts.preparation_count++;
    return true;
}

void prep_release(void) {
    counts.preparation_count--;
}

void note_response(int code) {
    if (code >= 100 && code < 600) counts.codes[code]++;
}

uint64_t pipeline_candidate(void) {
    counts.admission_candidates++;
    counts.admission_undecided++;
    return monotonic_ms() + response_ms;
}

bool pipeline_serialize_fail(void) {
    return fault("serialization_failure");
}

static void reject(void *request, enum rejection reason, record *r) {
    counts.admission_undecided--;
    counts.admission_rejected++;
    counts.rejected[reason]++;
    event("admission_rejected", r);
    if (request) respond(request, reason == SERIALIZATION ? 500 : 503);
}

/* HTTP expiry cannot settle a receipt or free a preparation still held by
 * the adapter. Keep its credit until completion or actual barrier release. */
static void observe_deadline(record *r, bool committed) {
    if (!r->deadline) return;
    r->deadline = 0;
    if (fixture && !r->setup) fixture->deadline_elapsed = true;
    if (r->request) {
        counts.deadline_observations++;
        event("deadline_observed", r);
        if (committed) respond(r->request, 503);
        else reject(r->request, EXPIRED, r);
        r->request = NULL;
    }
}

static void settle(uintptr_t attempt, bool ok) {
    record **slot = &outstanding;
    while (*slot && (*slot)->attempt != attempt) slot = &(*slot)->next;
    if (!*slot) {
        event("duplicate_completion", NULL);
        return;
    }
    record *r = *slot;
    *slot = r->next;
    if (monotonic_ms() >= r->deadline) observe_deadline(r, true);
    counts.outstanding--;
    counts.outstanding_bytes -= r->key_len + r->value_len;
    if (ok) counts.client_succeeded++;
    else counts.client_failed++;
    event(ok ? "client_succeeded" : "client_failed", r);
    if (fixture && !r->setup) fixture->completed = attempt;
    if (r->request) respond(r->request, ok ? 200 : 503);
    free(r);
}

static void delivered(rd_kafka_t *client, const rd_kafka_message_t *msg, void *opaque) {
    (void)client;
    (void)opaque;
    settle((uintptr_t)msg->_private, msg->err == RD_KAFKA_RESP_ERR_NO_ERROR);
}

static void commit(record *r, bool refused) {
    size_t bytes = r->key_len + r->value_len;
    if (monotonic_ms() >= r->deadline) observe_deadline(r, false);
    prep_release();
    if (!r->deadline && !r->setup) {
        event("late_receipt_fenced", r);
        free(r);
        return;
    }
    if (drain_deadline || refused || (!producer && !fixture) || fault("producer_unavailable") ||
        counts.outstanding >= max_records || bytes > max_bytes - counts.outstanding_bytes) {
        enum rejection why = drain_deadline ? DRAINING : refused ? REFUSED :
            ((!producer && !fixture) || fault("producer_unavailable")) ? UNAVAILABLE : FULL;
        reject(r->request, why, r);
        free(r);
        return;
    }
    counts.admission_undecided--;
    counts.admitted++;
    counts.outstanding++;
    counts.outstanding_bytes += bytes;
    r->next = outstanding;
    outstanding = r;
    event("receipt_committed", r);
    if (mode == ENQUEUE && r->request) {
        respond(r->request, 200);
        r->request = NULL;
    }
    if (fixture) {
        if (!fault("source_mutation_after_receipt")) capture(r);
        if (!fixture->name[0] || fault("confirm_ack_zero")) {
            settle(r->attempt, true);
            return;
        }
        event("delivery_held", r);
        return;
    }
    /* No blocking queue wait. The borrowed bytes outlive the SDK operation
     * until delivery report or producer destruction, even on HTTP timeout. */
    rd_kafka_resp_err_t error = rd_kafka_producev(producer,
        RD_KAFKA_V_TOPIC(topic), RD_KAFKA_V_KEY(r->bytes, r->key_len),
        RD_KAFKA_V_VALUE(r->bytes + r->key_len, r->value_len),
        RD_KAFKA_V_OPAQUE((void *)r->attempt), RD_KAFKA_V_END);
    if (error) settle(r->attempt, false);
}

static record *prepare(void *request, const char *key, size_t key_len,
                       const char *value, size_t value_len, uint64_t deadline) {
    record *r = value ? malloc(sizeof *r + key_len + value_len) : NULL;
    if (!r) {
        reject(request, SERIALIZATION, NULL);
        prep_release();
        return NULL;
    }
    *r = (record){ .request = request, .attempt = counts.admission_candidates,
                   .deadline = deadline, .key_len = key_len, .value_len = value_len,
                   .setup = request == NULL };
    memcpy(r->bytes, key, key_len);
    memcpy(r->bytes + key_len, value, value_len);
    return r;
}

void pipeline_submit(void *request, const char *key, size_t key_len,
                     char *value, size_t value_len, uint64_t deadline) {
    record *r = prepare(request, key, key_len, value, value_len, deadline);
    if (fault("source_mutation_after_receipt") && !fixture->source) {
        fixture->source = value;
        fixture->source_len = value_len;
    } else free(value);
    if (!r) return;
    if (fault("held_admission_then_success") || fault("held_admission_then_rejection") ||
        fault("admission_deadline_then_late_receipt") || fault("final_slot_race") ||
        fault("admission_failed_future")) {
        r->next = fixture->pending;
        fixture->pending = r;
        event("admission_held", r);
    } else {
        commit(r, fault("admission_throw"));
    }
}

static void release_admission(bool refused) {
    while (fixture->pending) {
        record *r = fixture->pending;
        fixture->pending = r->next;
        event("admission_released", r);
        commit(r, refused);
    }
}

/* Match the Rust receiver's native client arguments and delivery budget. */
static struct control {
    const char *name, *property;
    long value;
} controls[] = {
    {"acks", "acks", 1}, {"linger_ms", "linger.ms", 10},
    {"batch_bytes", "batch.size", 131072}, {"retries", "retries", 5},
    {"retry_backoff_ms", "retry.backoff.ms", 100}, {"request_timeout_ms", "request.timeout.ms", 5000},
    {"message_timeout_ms", "message.timeout.ms", 0}, {"queue_max_messages", "queue.buffering.max.messages", 1000000},
    {"producer_pool_size", NULL, 1}
};

static bool set_config(rd_kafka_conf_t *config, const char *key, const char *value) {
    char error[256];
    if (rd_kafka_conf_set(config, key, value, error, sizeof error) == RD_KAFKA_CONF_OK) return true;
    fprintf(stderr, "Invalid Kafka setting %s\n", key);
    return false;
}

int pipeline_init(int *wake_fd) {
    *wake_fd = -1;
    delivery = env("BENCHMARK_DELIVERY_MODE", "confirm");
    if (!strcmp(delivery, "http-only")) mode = HTTP_ONLY;
    else if (!strcmp(delivery, "enqueue")) mode = ENQUEUE;
    else if (!strcmp(delivery, "confirm")) mode = CONFIRM;
    else return -1;
    if (strcmp(env("BENCHMARK_TELEMETRY_PROFILE", "controlled"), "controlled") ||
        number("HTTP_SERVER_WORKERS", 1, 1) != 1 ||
        number("BENCHMARK_KAFKA_PRODUCER_POOL_SIZE", 1, 1) != 1) {
        fprintf(stderr, "C + H2O supports controlled telemetry and one worker and producer\n");
        return -1;
    }
    max_records = number("BENCHMARK_PIPELINE_MAX_RECORDS", 1024, 1);
    max_bytes = number("BENCHMARK_PIPELINE_MAX_BYTES", 16777216, 1);
    max_preparations = number("BENCHMARK_PREPARATION_MAX_REQUESTS", 128, 1);
    response_ms = number("BENCHMARK_HTTP_OUTCOME_TIMEOUT_MS", 30000, 1);
    drain_ms = number("BENCHMARK_DRAIN_TIMEOUT_MS", 30000, 1);
    topic = env("BENCHMARK_KAFKA_TOPIC", "bids");
    const char *acks = env("BENCHMARK_KAFKA_ACKS", "1");
    if (!strcmp(acks, "0") || !strcmp(acks, "none")) controls[0].value = 0;
    else if (!strcmp(acks, "all") || !strcmp(acks, "-1")) controls[0].value = -1;
    else if (strcmp(acks, "1") && strcmp(acks, "leader")) return -1;
    if (mode == CONFIRM && controls[0].value == 0) {
        fprintf(stderr, "confirm does not support acknowledgements=0\n");
        return -1;
    }
    long linger = controls[1].value = number("BENCHMARK_KAFKA_LINGER_MS", 10, 0);
    controls[2].value = number("BENCHMARK_KAFKA_BATCH_BYTES", 131072, 1);
    long retries = controls[3].value = number("BENCHMARK_KAFKA_RETRIES", 5, 0);
    long backoff = controls[4].value = number("BENCHMARK_KAFKA_RETRY_BACKOFF_MS", 100, 0);
    long timeout = controls[5].value = number("BENCHMARK_KAFKA_REQUEST_TIMEOUT_MS", 5000, 1);
    controls[6].value = timeout * (1 + retries) + retries * backoff + (linger > 1000 ? linger : 1000);
    if (!strcmp(env("BENCHMARK_CONFORMANCE", "0"), "1")) {
        const char *token = env("BENCHMARK_CONFORMANCE_TOKEN", "");
        if (!token[strspn(token, " \t\r\n")] || max_records != 1024 ||
            max_bytes != 16777216 || max_preparations != 128) return -1;
        conformance_token = token;
        fixture = calloc(1, sizeof *fixture);
        return fixture ? 0 : -1;
    }
    if (mode == HTTP_ONLY) return 0;
    rd_kafka_conf_t *config = rd_kafka_conf_new();
    rd_kafka_conf_set_dr_msg_cb(config, delivered);
    if (!set_config(config, "bootstrap.servers", env("KAFKA_BOOTSTRAP_SERVERS", "localhost:9092")) ||
        !set_config(config, "client.id", "c-h2o-receiver") ||
        !set_config(config, "statistics.interval.ms", "0") ||
        !set_config(config, "log_level", "0")) goto fail;
    for (struct control *c = controls; c->property; c++) {
        char raw[32];
        snprintf(raw, sizeof raw, "%ld", c->value);
        if (!set_config(config, c->property, raw)) goto fail;
    }
    *wake_fd = eventfd(0, EFD_NONBLOCK | EFD_CLOEXEC);
    if (*wake_fd < 0) {
        perror("Kafka eventfd");
        goto fail;
    }
    char error[256];
    producer = rd_kafka_new(RD_KAFKA_PRODUCER, config, error, sizeof error);
    if (!producer) {
        fprintf(stderr, "Could not construct librdkafka producer\n");
        close(*wake_fd);
        goto fail;
    }
    /* Signal an empty-to-nonempty transition on the queue served by rd_kafka_poll. */
    rd_kafka_queue_t *queue = rd_kafka_queue_get_main(producer);
    const uint64_t one = 1;
    rd_kafka_queue_io_event_enable(queue, *wake_fd, &one, sizeof(one));
    rd_kafka_queue_destroy(queue);
    return 0;
fail:
    rd_kafka_conf_destroy(config);
    return -1;
}

static char *encode(doc *d, json *root) {
    yyjson_mut_doc_set_root(d, root);
    char *s = yyjson_mut_write(d, 0, NULL);
    yyjson_mut_doc_free(d);
    return s;
}

static json *bounds(doc *d) {
    json *b = yyjson_mut_obj(d);
    yyjson_mut_obj_add_uint(d, b, "max_records", max_records);
    yyjson_mut_obj_add_uint(d, b, "max_bytes", max_bytes);
    yyjson_mut_obj_add_uint(d, b, "max_preparations", max_preparations);
    yyjson_mut_obj_add_uint(d, b, "http_outcome_timeout_ms", response_ms);
    yyjson_mut_obj_add_uint(d, b, "drain_timeout_ms", drain_ms);
    return b;
}

static json *state(doc *d) {
    json *s = yyjson_mut_obj(d);
#define COUNT(name) yyjson_mut_obj_add_uint(d, s, #name, counts.name)
    COUNT(admission_candidates);
    COUNT(admitted);
    COUNT(admission_rejected);
    COUNT(admission_undecided);
    COUNT(client_succeeded);
    COUNT(client_failed);
    COUNT(abandoned_unknown);
    COUNT(outstanding);
    COUNT(outstanding_bytes);
    COUNT(preparation_count);
    COUNT(preparation_rejected);
    COUNT(deadline_observations);
#undef COUNT
    json *rejects = yyjson_mut_obj_add_obj(d, s, "admission_rejection_reasons");
    for (size_t i = 0; i < sizeof reasons / sizeof *reasons; i++)
        if (counts.rejected[i]) yyjson_mut_obj_add_uint(d, rejects, reasons[i], counts.rejected[i]);
    json *http = yyjson_mut_obj_add_obj(d, s, "http_status_counts");
    for (int i = 100; i < 600; i++) {
        if (!counts.codes[i]) continue;
        char key[4];
        snprintf(key, sizeof key, "%d", i);
        yyjson_mut_obj_add(http, yyjson_mut_strcpy(d, key), yyjson_mut_uint(d, counts.codes[i]));
    }
    yyjson_mut_obj_add_val(d, s, "effective_bounds", bounds(d));
    yyjson_mut_obj_add_val(d, s, "configured_bounds", bounds(d));
    yyjson_mut_obj_add_str(d, s, "scope", "container_process");
    yyjson_mut_obj_add_str(d, s, "drain_result", drain_result);
    yyjson_mut_obj_add_bool(d, s, "closing", drain_deadline != 0);
    yyjson_mut_obj_add_bool(d, s, "teardown_confirmed", stopped);
    return s;
}

char *pipeline_state(void) {
    doc *d = yyjson_mut_doc_new(NULL);
    return encode(d, state(d));
}

static void cgroup(doc *d, json *runtime) {
    json *g = yyjson_mut_obj_add_obj(d, runtime, "cgroup");
    FILE *f = fopen("/sys/fs/cgroup/memory.max", "r");
    long memory, quota, period;
    if (f && fscanf(f, "%ld", &memory) == 1) yyjson_mut_obj_add_int(d, g, "memory_max_bytes", memory);
    if (f) fclose(f);
    f = fopen("/sys/fs/cgroup/cpu.max", "r");
    if (f && fscanf(f, "%ld %ld", &quota, &period) == 2) {
        yyjson_mut_obj_add_int(d, g, "cpu_quota_us", quota);
        yyjson_mut_obj_add_int(d, g, "cpu_period_us", period);
    }
    if (f) fclose(f);
    f = fopen("/sys/fs/cgroup/cpuset.cpus.effective", "r");
    char cpus[8193];
    if (f && fscanf(f, "%8192s", cpus) == 1) yyjson_mut_obj_add_strcpy(d, g, "cpuset_cpus_effective", cpus);
    if (f) fclose(f);
}

char *pipeline_runtime(void) {
    doc *d = yyjson_mut_doc_new(NULL);
    json *root = yyjson_mut_obj(d);
    yyjson_mut_obj_add_int(d, root, "schema_version", 1);
    yyjson_mut_obj_add_str(d, root, "lane", "c-h2o");
    yyjson_mut_obj_add_str(d, root, "scope", "process");
    yyjson_mut_obj_add_str(d, root, "delivery_mode", delivery);
    json *t = yyjson_mut_obj_add_obj(d, root, "telemetry");
    yyjson_mut_obj_add_str(d, t, "profile", "controlled");
    yyjson_mut_obj_add_bool(d, t, "access_log", false);
    yyjson_mut_obj_add_bool(d, t, "tracing", false);
    yyjson_mut_obj_add_bool(d, t, "trace_export", false);
    yyjson_mut_obj_add_bool(d, t, "body_size_metrics", false);
    yyjson_mut_obj_add_bool(d, t, "request_latency_histogram", false);
    yyjson_mut_obj_add_str(d, t, "evidence", "No access logger, tracing, histograms or per-body metrics registered. SDK statistics and logs disabled.");
    json *runtime = yyjson_mut_obj_add_obj(d, root, "runtime");
    yyjson_mut_obj_add_int(d, runtime, "pid", getpid());
    yyjson_mut_obj_add_str(d, runtime, "kind", "c-h2o");
    yyjson_mut_obj_add_str(d, runtime, "version", H2O_VERSION);
    json *http = yyjson_mut_obj_add_obj(d, runtime, "http_parallelism");
    yyjson_mut_obj_add_str(d, http, "control", "HTTP_SERVER_WORKERS");
    yyjson_mut_obj_add_int(d, http, "requested", 1);
    yyjson_mut_obj_add_int(d, http, "effective", 1);
    yyjson_mut_obj_add_str(d, http, "evidence", "A single H2O event loop serves all requests on the main thread, including this readback.");
    cgroup(d, runtime);
    json *p = yyjson_mut_obj_add_obj(d, root, "producer");
    yyjson_mut_obj_add_str(d, p, "client", fixture ? "controlled-pipeline-transport" : "librdkafka");
    yyjson_mut_obj_add_str(d, p, "version", fixture ? "adapter-v1" : rd_kafka_version_str());
    yyjson_mut_obj_add_bool(d, p, "validation_transport", fixture != NULL);
    yyjson_mut_obj_add_int(d, p, "instances", producer != NULL);
    json *settings = yyjson_mut_obj_add_obj(d, p, "controls");
    for (size_t i = 0; i < sizeof controls / sizeof *controls; i++) {
        struct control c = controls[i];
        json *s = yyjson_mut_obj_add_obj(d, settings, c.name);
        yyjson_mut_obj_add_int(d, s, "requested", c.value);
        yyjson_mut_obj_add_str(d, s, "status", producer ? "applied" : "not_applicable");
        if (!producer) {
            yyjson_mut_obj_add_null(d, s, "applied");
            yyjson_mut_obj_add_null(d, s, "effective");
            yyjson_mut_obj_add_str(d, s, "evidence", "No Kafka producer constructed");
            continue;
        }
        yyjson_mut_obj_add_int(d, s, "applied", c.value);
        char value[64];
        size_t n = sizeof value;
        if (!c.property) {
            yyjson_mut_obj_add_int(d, s, "effective", producer != NULL);
            yyjson_mut_obj_add_str(d, s, "evidence", "One live rd_kafka_t producer");
        } else if (rd_kafka_conf_get(rd_kafka_conf(producer), c.property, value, &n) == RD_KAFKA_CONF_OK) {
            yyjson_mut_obj_add_strcpy(d, s, "effective", value);
            yyjson_mut_obj_add_str(d, s, "evidence", "rd_kafka_conf_get on live producer");
        } else {
            yyjson_mut_obj_add_null(d, s, "effective");
            yyjson_mut_obj_add_str(d, s, "evidence", "Constructor setting, getter unavailable");
        }
    }
    json *pipeline = yyjson_mut_obj_add_obj(d, root, "pipeline");
    yyjson_mut_obj_add_val(d, pipeline, "effective_bounds", bounds(d));
    return encode(d, root);
}

static void log_state(const char *phase) {
    char *snapshot = pipeline_state();
    printf("benchmark_drain_%s %s\n", phase, snapshot ? snapshot : "{}");
    fflush(stdout);
    free(snapshot);
}

void pipeline_begin_drain(void) {
    if (drain_deadline) return;
    drain_deadline = monotonic_ms() + drain_ms;
    drain_result = "draining";
    event("drain_started", NULL);
    log_state("start");
    if (fixture) {
        release_admission(true);
        while (fixture->permits) {
            fixture->permits--;
            prep_release();
        }
    }
}

void pipeline_poll(void) {
    if (stopped) return;
    if (producer) rd_kafka_poll(producer, 0);
    uint64_t now = monotonic_ms();
    if (fixture) {
        if (fault("admission_failed_future")) release_admission(true);
        for (record *r = fixture->pending; r; r = r->next)
            if (now >= r->deadline) observe_deadline(r, false);
    }
    for (record *r = outstanding; r; r = r->next)
        if (now >= r->deadline) observe_deadline(r, true);

    if (!drain_deadline) return;
    bool busy = counts.preparation_count || counts.admission_undecided || outstanding;
    if (busy && now < drain_deadline) return;
    drain_result = busy ? "timed_out" : "settled";
    if (producer) {
        rd_kafka_destroy(producer);
        producer = NULL;
    }
    /* No further SDK callback or controlled outcome can run past teardown. */
    stopped = true;
    event("teardown_confirmed", NULL);
    while (outstanding) {
        record *r = outstanding;
        outstanding = r->next;
        counts.outstanding--;
        counts.outstanding_bytes -= r->key_len + r->value_len;
        counts.abandoned_unknown++;
        if (r->request) respond(r->request, 503);
        free(r);
    }
    if (fixture && fixture->drain)
        yyjson_mut_obj_add_val(fixture->trace, fixture->drain, "after", state(fixture->trace));
    log_state("end");
}

bool pipeline_drained(void) {
    return stopped;
}

void pipeline_stop(void) {
    if (fixture) {
        yyjson_mut_doc_free(fixture->trace);
        free(fixture->source);
        free(fixture);
    }
}

/* Conformance commands drive the same commit, settlement and drain paths.
 * Store snapshots after real setup, never reset the aggregate counters. */
static bool configure(const char *id, const char *name) {
    if (!id || !name || !*id || !*name || strlen(name) >= sizeof fixture->name ||
        strlen(id) > 128 || counts.preparation_count || outstanding) return false;
    yyjson_mut_doc_free(fixture->trace);
    free(fixture->source);
    memset(fixture, 0, sizeof *fixture);
    strcpy(fixture->name, name);
    doc *d = fixture->trace = yyjson_mut_doc_new(NULL);
    json *trace = yyjson_mut_obj(d);
    yyjson_mut_doc_set_root(d, trace);
    yyjson_mut_obj_add_strcpy(d, trace, "case_id", id);
    yyjson_mut_obj_add_str(d, trace, "fault", fixture->name);
    fixture->events = yyjson_mut_obj_add_arr(d, trace, "events");
    fixture->records = yyjson_mut_obj_add_arr(d, trace, "records");

    if (fault("preparation_limit")) {
        while (fixture->permits < max_preparations && prep_acquire()) fixture->permits++;
    } else if (mode != HTTP_ONLY) {
        unsigned n = fault("backlog_record_limit") ? 1024 : fault("final_slot_race") ? 1023 :
                     fault("backlog_byte_limit") ? 256 : 0;
        static const char filler[65535] = {0};
        for (unsigned i = 0; i < n; i++) {
            if (!prep_acquire()) return false;
            record *r = prepare(NULL, "k", 1, filler, n == 256 ? sizeof filler : 1, pipeline_candidate());
            if (!r) return false;
            commit(r, false);
        }
    }
    json *setup = yyjson_mut_obj_add_obj(d, trace, "setup");
    yyjson_mut_obj_add_uint(d, setup, "records", counts.outstanding);
    yyjson_mut_obj_add_uint(d, setup, "bytes", counts.outstanding_bytes);
    yyjson_mut_obj_add_uint(d, setup, "preparations", fixture->permits);
    yyjson_mut_obj_add_val(d, trace, "baseline", state(d));
    return true;
}

static void release_delivery(bool success, bool cleanup) {
    for (record *r = outstanding, *next; r; r = next) {
        next = r->next;
        if (r->setup && !cleanup) continue;
        if (fault("source_mutation_after_receipt")) capture(r);
        event("delivery_released", r);
        settle(r->attempt, success);
    }
}

static int command(yyjson_val *obj) {
    if (drain_deadline) return 409;
    const char *action = yyjson_get_str(yyjson_obj_get(obj, "action"));
    if (!action) return 400;
    if (!strcmp(action, "configure")) {
        return configure(yyjson_get_str(yyjson_obj_get(obj, "case_id")),
                         yyjson_get_str(yyjson_obj_get(obj, "fault"))) ? 200 : 409;
    }
    if (!fixture->trace) return 409;
    if (!strcmp(action, "release_admission")) release_admission(false);
    else if (!strcmp(action, "reject_admission")) release_admission(true);
    else if (!strcmp(action, "release_delivery")) release_delivery(true, false);
    else if (!strcmp(action, "fail_delivery")) release_delivery(false, false);
    else if (!strcmp(action, "duplicate_completion") && fixture->completed) settle(fixture->completed, true);
    else if (!strcmp(action, "cleanup")) {
        release_admission(true);
        release_delivery(true, true);
        while (fixture->permits) {
            fixture->permits--;
            prep_release();
        }
        free(fixture->source);
        fixture->source = NULL;
        fixture->name[0] = 0;
    } else if (!strcmp(action, "mutate_source") && fixture->source) {
        doc *d = fixture->trace;
        json *m = yyjson_mut_obj_add_obj(d, yyjson_mut_doc_get_root(d), "mutation");
        base64(d, m, "before_value_base64", fixture->source, fixture->source_len);
        memset(fixture->source, 'x', fixture->source_len);
        base64(d, m, "after_value_base64", fixture->source, fixture->source_len);
        yyjson_mut_obj_add_bool(d, m, "performed", true);
        yyjson_mut_obj_add_str(d, m, "evidence", "Overwrote the handler's serialization buffer after the receipt copied its bytes.");
        event("source_mutated", NULL);
        free(fixture->source);
        fixture->source = NULL;
    } else if (!strcmp(action, "drain")) {
        doc *d = fixture->trace;
        fixture->drain = yyjson_mut_obj_add_obj(d, yyjson_mut_doc_get_root(d), "drain");
        yyjson_mut_obj_add_val(d, fixture->drain, "before", state(d));
        pipeline_begin_drain();
        return 0;
    } else return 400;
    return 200;
}

char *pipeline_control(const char *body, size_t len, int *status) {
    *status = fixture ? 200 : 404;
    if (fixture && body) {
        yyjson_doc *cmd = yyjson_read(body, len, 0);
        *status = cmd ? command(yyjson_doc_get_root(cmd)) : 400;
        yyjson_doc_free(cmd);
    }
    if (*status != 200) return NULL;
    doc *d = yyjson_mut_doc_new(NULL);
    json *root = fixture->trace ? yyjson_mut_val_mut_copy(d, yyjson_mut_doc_get_root(fixture->trace))
                                : yyjson_mut_obj(d);
    if (!fixture->trace) yyjson_mut_obj_add_arr(d, root, "events");
    yyjson_mut_obj_add_bool(d, root, "enabled", true);
    yyjson_mut_obj_add_val(d, root, "state", state(d));
    unsigned pending = 0, held = 0;
    for (record *r = fixture->pending; r; r = r->next) pending++;
    for (record *r = outstanding; r; r = r->next) if (!r->setup) held++;
    yyjson_mut_obj_add_uint(d, root, "held_admission", pending);
    yyjson_mut_obj_add_uint(d, root, "held_delivery", held);
    yyjson_mut_obj_add_bool(d, root, "deadline_elapsed", fixture->deadline_elapsed);
    return encode(d, root);
}
