#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

enum delivery { HTTP_ONLY, ENQUEUE, CONFIRM };
extern enum delivery mode;
extern const char *conformance_token;

/* All state and delivery callbacks run on the H2O event loop.
 * The loop owns wake_fd (if set) and closes it after producer teardown. */
int pipeline_init(int *wake_fd);
void pipeline_poll(void);
void pipeline_begin_drain(void);
bool pipeline_drained(void);
void pipeline_stop(void);
uint64_t monotonic_ms(void);

bool prep_acquire(void);
void prep_release(void);
void note_response(int code);
uint64_t pipeline_candidate(void);
bool pipeline_serialize_fail(void);
/* Takes the preparation lease, malloc'd value (NULL on failure) and
 * response handle. The caller may release its key after this returns. */
void pipeline_submit(void *request, const char *key, size_t key_len,
                     char *value, size_t value_len, uint64_t deadline);
void respond(void *request, int status);

/* Caller frees returned JSON. A zero control status means await the drain. */
char *pipeline_state(void);
char *pipeline_runtime(void);
char *pipeline_control(const char *body, size_t len, int *status);
