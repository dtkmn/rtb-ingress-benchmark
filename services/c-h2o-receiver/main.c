#include "input.h"
#include "pipeline.h"
#include <errno.h>
#include <h2o.h>
#include <netinet/in.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <unistd.h>

#define PORT 8080
#define MATCH(v, s) h2o_memis((v).base, (v).len, H2O_STRLIT(s))

static h2o_accept_ctx_t accept_ctx;
static volatile sig_atomic_t stopping;

/* The request pool and a deferred reply can finish in either order. Only
 * the event loop touches this handle, including Kafka delivery callbacks. */
struct exchange {
    h2o_req_t *req;
    bool bid, preparing, pending;
    char *body;
    size_t len;
};

static struct exchange *drain_request;

static void dispose(void *slot)
{
    struct exchange *x = *(struct exchange **)slot;
    if (x->preparing)
        prep_release();
    free(x->body);
    x->req = NULL;
    if (!x->pending)
        free(x);
}

static void reply(h2o_req_t *req, int status, const char *body)
{
    req->res.status = status;
    switch (status) {
    case 200: req->res.reason = "OK"; break;
    case 204: req->res.reason = "No Content"; break;
    case 400: req->res.reason = "Bad Request"; break;
    case 404: req->res.reason = "Not Found"; break;
    case 409: req->res.reason = "Conflict"; break;
    case 413: req->res.reason = "Content Too Large"; break;
    case 415: req->res.reason = "Unsupported Media Type"; break;
    case 503: req->res.reason = "Service Unavailable"; break;
    default: req->res.reason = "Internal Server Error"; break;
    }
    if (body)
        h2o_add_header(&req->pool, &req->res.headers, H2O_TOKEN_CONTENT_TYPE, NULL, H2O_STRLIT("application/json"));
    req->res.content_length = body ? strlen(body) : 0;
    h2o_send_inline(req, body ? body : "", req->res.content_length);
}

static void finish(struct exchange *x, int status, const char *body)
{
    x->pending = false;
    if (!x->req) {
        free(x);
        return;
    }
    if (x->preparing) {
        x->preparing = false;
        prep_release();
    }
    if (x->bid)
        note_response(status);
    reply(x->req, status, body);
}

void respond(void *request, int status)
{
    finish(request, status, status == 200 ? "{\"status\":\"accepted\"}" : NULL);
}

static void control(struct exchange *x, const char *data, size_t len)
{
    int status;
    char *json = pipeline_control(data, len, &status);
    if (status == 0) {
        x->pending = true;
        drain_request = x;
    } else {
        finish(x, status, json);
    }
    free(json);
}

static void process_bid(struct exchange *x, char *data, size_t len)
{
    struct bid bid;
    int status = parse_bid(data, len, &bid);
    free(x->body);
    x->body = NULL;
    if (status != 200) {
        respond(x, status);
    } else if (mode == HTTP_ONLY) {
        yyjson_doc_free(bid.doc);
        respond(x, 200);
    } else {
        uint64_t deadline = pipeline_candidate();
        size_t value_len = 0;
        char *value = serialize_bid(&bid, &value_len);
        x->preparing = false; /* pipeline_submit takes the lease */
        x->pending = true;
        pipeline_submit(x, bid.key, bid.key_len, value, value_len, deadline);
        yyjson_doc_free(bid.doc);
    }
}

/* Stop a rejected stream after starting its response. Unread bytes must
 * never be interpreted as a second HTTP/1 request. */
static void stop_body(h2o_req_t *req)
{
    if (req->proceed_req)
        req->proceed_req(req, h2o_httpclient_error_is_eos);
}

static int fragment(void *ctx, int last)
{
    struct exchange *x = ctx;
    h2o_req_t *req = x->req;
    h2o_iovec_t part = req->entity;
    if (part.len > BODY_LIMIT - x->len) {
        free(x->body);
        x->body = NULL;
        if (!last)
            req->http1_is_persistent = 0;
        finish(x, 413, NULL);
        if (!last)
            stop_body(req);
        return 0;
    }
    /* A complete body in the first fragment needs no application copy. */
    if (!last || x->body) {
        if (!x->body)
            x->body = h2o_mem_alloc(BODY_LIMIT);
        if (part.len)
            memcpy(x->body + x->len, part.base, part.len);
        x->len += part.len;
        if (!last) {
            req->proceed_req(req, NULL);
            return 0;
        }
        part = h2o_iovec_init(x->body, x->len);
    }
    if (x->bid)
        process_bid(x, part.base, part.len);
    else
        control(x, part.base ? part.base : "", part.len);
    return 0;
}

static bool valid_headers(const h2o_headers_t *headers)
{
    ssize_t type = h2o_find_header(headers, H2O_TOKEN_CONTENT_TYPE, -1);
    if (type < 0 || h2o_find_header(headers, H2O_TOKEN_CONTENT_TYPE, type) >= 0)
        return false;
    h2o_iovec_t value = headers->entries[type].value;
    if (!json_media_type(value.base, value.len))
        return false;
    ssize_t encoding = h2o_find_header(headers, H2O_TOKEN_CONTENT_ENCODING, -1);
    if (encoding < 0)
        return true;
    value = headers->entries[encoding].value;
    return h2o_find_header(headers, H2O_TOKEN_CONTENT_ENCODING, encoding) < 0 &&
           identity_encoding(value.base, value.len);
}

static bool authorized(const h2o_headers_t *headers)
{
    if (!conformance_token)
        return false;
    ssize_t i = h2o_find_header_by_str(headers, H2O_STRLIT("x-conformance-token"), -1);
    if (i < 0 || h2o_find_header_by_str(headers, H2O_STRLIT("x-conformance-token"), i) >= 0)
        return false;
    h2o_iovec_t token = headers->entries[i].value;
    return h2o_memis(token.base, token.len, conformance_token, strlen(conformance_token));
}

static int on_request(h2o_handler_t *handler, h2o_req_t *req)
{
    (void)handler;
    bool get = MATCH(req->method, "GET"), post = MATCH(req->method, "POST");
    bool bid = post && MATCH(req->path_normalized, "/bid-request");
    bool adapter = (get || post) && MATCH(req->path_normalized, "/benchmark/conformance") &&
                   authorized(&req->headers);
    if (!bid && !adapter) {
        char *json = NULL;
        if (req->proceed_req)
            req->http1_is_persistent = 0;
        if (get && MATCH(req->path_normalized, "/health"))
            reply(req, 200, "{\"status\":\"UP\"}");
        else if (get && MATCH(req->path_normalized, "/benchmark/state"))
            reply(req, 200, json = pipeline_state());
        else if (get && MATCH(req->path_normalized, "/benchmark/runtime"))
            reply(req, 200, json = pipeline_runtime());
        else
            reply(req, 404, NULL);
        free(json);
        stop_body(req);
        return 0;
    }

    struct exchange **slot = h2o_mem_alloc_shared(&req->pool, sizeof(*slot), dispose);
    struct exchange *x = *slot = h2o_mem_alloc(sizeof(*x));
    *x = (struct exchange){.req = req, .bid = bid};
    if (bid && !valid_headers(&req->headers))
        respond(x, 415);
    else if (bid && !prep_acquire())
        respond(x, 503);
    else if (adapter && get)
        control(x, NULL, 0);
    else if (adapter && drain_request)
        finish(x, 409, NULL);
    else {
        x->preparing = bid;
        req->write_req.cb = fragment;
        req->write_req.ctx = x;
        return fragment(x, req->proceed_req == NULL);
    }
    stop_body(req);
    return 0;
}

static void on_accept(h2o_socket_t *listener, const char *error)
{
    if (error || stopping)
        return;
    h2o_socket_t *sock = h2o_evloop_socket_accept(listener);
    if (sock) {
        /* H2O supplies the first socket fragment before calling on_request. */
        h2o_evloop_socket_set_max_read_size(sock, 8192);
        h2o_accept(&accept_ctx, sock);
    }
}

static void on_kafka_ready(h2o_socket_t *sock, const char *error)
{
    if (error) {
        fprintf(stderr, "Kafka wake-up failed: %s\n", error);
        h2o_socket_read_stop(sock);
        return;
    }
    /* Consume the signal only. The loop calls pipeline_poll after dispatch. */
    h2o_buffer_consume(&sock->input, sock->input->size);
}

static int healthcheck(void)
{
    struct sockaddr_in addr = {.sin_family = AF_INET, .sin_port = htons(PORT),
                               .sin_addr.s_addr = htonl(INADDR_LOOPBACK)};
    const char query[] = "GET /health HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n";
    char prefix[sizeof("HTTP/1.1 200 ") - 1];
    alarm(3);
    int fd = socket(AF_INET, SOCK_STREAM, 0);
    if (fd < 0 || connect(fd, (struct sockaddr *)&addr, sizeof(addr)) ||
        send(fd, query, sizeof(query) - 1, 0) != sizeof(query) - 1 ||
        recv(fd, prefix, sizeof(prefix), MSG_WAITALL) != sizeof(prefix))
        return 1;
    close(fd);
    return memcmp(prefix, "HTTP/1.1 200 ", sizeof(prefix)) != 0;
}

static void request_stop(int signum)
{
    (void)signum;
    stopping = 1;
}

int main(int argc, char **argv)
{
    signal(SIGPIPE, SIG_IGN);
    if (argc == 2 && !strcmp(argv[1], "healthcheck"))
        return healthcheck();
    signal(SIGTERM, request_stop);
    signal(SIGINT, request_stop);
    int wake_fd;
    if (argc != 1 || pipeline_init(&wake_fd) != 0)
        return 1;

    struct sockaddr_in addr = {.sin_family = AF_INET, .sin_port = htons(PORT)};
    int fd = socket(AF_INET, SOCK_STREAM, 0), reuse = 1;
    if (fd < 0 || setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &reuse, sizeof(reuse)) ||
        bind(fd, (struct sockaddr *)&addr, sizeof(addr)) || listen(fd, SOMAXCONN)) {
        perror("listen");
        return 1;
    }
    h2o_globalconf_t config;
    h2o_context_t ctx;
    h2o_config_init(&config);
    /* Enforce the tighter application limit in fragment(), after media checks.
     * H2O's own limit rejects Content-Length before dispatching the handler. */
    config.max_request_entity_size = SIZE_MAX;
    h2o_hostconf_t *host = h2o_config_register_host(&config, h2o_iovec_init(H2O_STRLIT("default")), 65535);
    h2o_handler_t *handler = h2o_create_handler(h2o_config_register_path(host, "/", 0), sizeof(*handler));
    handler->supports_request_streaming = 1;
    handler->on_req = on_request;
    h2o_context_init(&ctx, h2o_evloop_create(), &config);
    accept_ctx.ctx = &ctx;
    accept_ctx.hosts = config.hosts;
    h2o_socket_t *listener = h2o_evloop_socket_create(ctx.loop, fd, H2O_SOCKET_FLAG_DONT_READ);
    h2o_socket_read_start(listener, on_accept);
    h2o_socket_t *wakeup = NULL;
    if (wake_fd >= 0) {
        wakeup = h2o_evloop_socket_create(ctx.loop, wake_fd, 0);
        h2o_socket_read_start(wakeup, on_kafka_ready);
    }

    int result = 0;
    do {
        if (stopping && listener) {
            h2o_socket_close(listener);
            listener = NULL;
            pipeline_begin_drain();
            h2o_context_request_shutdown(&ctx);
        }
        if (h2o_evloop_run(ctx.loop, mode == HTTP_ONLY ? 50 : 1) < 0 && errno != EINTR) {
            perror("event loop");
            stopping = 1;
            result = 1;
        }
        pipeline_poll();
        if (drain_request && pipeline_drained()) {
            control(drain_request, NULL, 0);
            drain_request = NULL;
        }
    } while (listener || !pipeline_drained());
    if (wakeup)
        h2o_socket_close(wakeup);
    h2o_evloop_run(ctx.loop, 0);
    pipeline_stop();
    return result;
}
