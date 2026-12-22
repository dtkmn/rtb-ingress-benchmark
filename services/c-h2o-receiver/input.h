#pragma once

#include <stdbool.h>
#include <yyjson.h>

#define BODY_LIMIT 65536

struct bid {
    yyjson_doc *doc;
    const char *key;
    size_t key_len;
};

bool json_media_type(const char *text, size_t len);
bool identity_encoding(const char *text, size_t len);
/* Only status 200 retains a decoded document. The caller frees it after use. */
int parse_bid(char *body, size_t len, struct bid *bid);
char *serialize_bid(const struct bid *bid, size_t *len);
