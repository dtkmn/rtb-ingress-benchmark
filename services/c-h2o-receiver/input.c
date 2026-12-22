#include "input.h"
#include "pipeline.h"
#include <string.h>
#include <strings.h>

/* Consume one case-insensitive ASCII token and surrounding horizontal space. */
static bool take(const char **p, const char *end, const char *token)
{
    while (*p < end && (**p == ' ' || **p == '\t'))
        ++*p;
    size_t len = strlen(token);
    if ((size_t)(end - *p) < len || strncasecmp(*p, token, len) != 0)
        return false;
    *p += len;
    while (*p < end && (**p == ' ' || **p == '\t'))
        ++*p;
    return true;
}

bool json_media_type(const char *p, size_t len)
{
    const char *end = p + len;
    if (!take(&p, end, "application/json"))
        return false;
    return p == end || (take(&p, end, ";") && take(&p, end, "charset") &&
                        take(&p, end, "=") && (take(&p, end, "utf-8") || take(&p, end, "\"utf-8\"")) &&
                        p == end);
}

bool identity_encoding(const char *p, size_t len)
{
    const char *end = p + len;
    return take(&p, end, "identity") && p == end;
}

static bool valid_string(yyjson_val *value, bool is_id)
{
    const unsigned char *s = (const unsigned char *)yyjson_get_str(value);
    if (!s)
        return false;
    bool nonblank = false;
    size_t scalars = 0;
    /* yyjson has validated UTF-8 and decoded surrogate pairs. Count leading bytes. */
    for (size_t i = 0; i < yyjson_get_len(value); ++i) {
        scalars += (s[i] & 0xc0) != 0x80;
        if (s[i] != ' ' && (s[i] < 9 || s[i] > 13))
            nonblank = true;
    }
    return is_id ? nonblank && scalars <= 256 : scalars <= 4096;
}

/* yyjson validates the number grammar. Compare decimal positions to avoid
 * rounding into 0 or 1, even for an exponent too large for a machine word. */
static int exact_lmt(yyjson_val *value)
{
    const char *p = yyjson_get_raw(value);
    if (!p)
        return -1;
    const char *end = p + yyjson_get_len(value);
    bool negative = *p == '-';
    p += negative;
    int digits = 0, whole = -1, one = -1;
    for (; p < end && *p != 'e' && *p != 'E'; ++p) {
        if (*p == '.') {
            whole = digits;
            continue;
        }
        if (*p != '0') {
            if (negative || *p != '1' || one != -1)
                return -1;
            one = digits;
        }
        ++digits;
    }
    if (one == -1)
        return 0;
    if (whole == -1)
        whole = digits;
    int exponent = 0;
    if (p < end) {
        ++p;
        bool minus = *p == '-';
        if (minus || *p == '+')
            ++p;
        for (; p < end; ++p) {
            exponent = exponent * 10 + (*p - '0');
            if (exponent > BODY_LIMIT)
                return -1;
        }
        if (minus)
            exponent = -exponent;
    }
    return exponent == one + 1 - whole ? 1 : -1;
}

/* Looking up each allowed name once and comparing the member count catches
 * unknowns and duplicate decoded names, including escaped spellings. */
static int validate(yyjson_val *root, struct bid *bid)
{
    static const char *const objects[] = {"site", "app", "device", "user"};
    static const char *const fields[][5] = {
        {"id", "domain"}, {"id", "bundle"}, {"ip", "os", "ua", "lmt"}, {"id"}
    };
    yyjson_val *id = yyjson_obj_get(root, "id");
    if (!valid_string(id, true))
        return 400;
    size_t known = 1;
    bool source = false, device = false, filtered = false;
    for (size_t i = 0; i < sizeof(objects) / sizeof(*objects); ++i) {
        yyjson_val *obj = yyjson_obj_get(root, objects[i]);
        if (!obj)
            continue;
        ++known;
        if (yyjson_is_null(obj))
            continue;
        if (!yyjson_is_obj(obj))
            return 400;
        source |= i < 2;
        device |= i == 2;
        size_t count = 0;
        for (size_t j = 0; fields[i][j]; ++j) {
            yyjson_val *v = yyjson_obj_get(obj, fields[i][j]);
            if (!v)
                continue;
            ++count;
            if (strcmp(fields[i][j], "lmt") == 0) {
                int limit = exact_lmt(v);
                if (limit < 0)
                    return 400;
                filtered |= limit == 1;
            } else if (!yyjson_is_null(v)) {
                if (!valid_string(v, false))
                    return 400;
                if (strcmp(fields[i][j], "ip") == 0 && yyjson_get_len(v) >= 6)
                    filtered |= memcmp(yyjson_get_str(v), "10.10.", 6) == 0;
            }
        }
        if (count != yyjson_obj_size(obj))
            return 400;
    }
    if (!source || !device || known != yyjson_obj_size(root))
        return 400;
    if (filtered)
        return 204;
    bid->key = yyjson_get_str(id);
    bid->key_len = yyjson_get_len(id);
    return 200;
}

int parse_bid(char *body, size_t len, struct bid *bid)
{
    yyjson_read_err error;
    bid->doc = yyjson_read_opts(body, len, YYJSON_READ_NUMBER_AS_RAW, NULL, &error);
    if (!bid->doc)
        return error.code == YYJSON_READ_ERROR_MEMORY_ALLOCATION ? 500 : 400;
    int status = validate(yyjson_doc_get_root(bid->doc), bid);
    if (status != 200)
        yyjson_doc_free(bid->doc);
    return status;
}

static bool populate(yyjson_mut_doc *doc, yyjson_val *input, const struct bid *bid)
{
    yyjson_mut_val *root = yyjson_mut_obj(doc);
    if (!root || !yyjson_mut_obj_add_strn(doc, root, "id", bid->key, bid->key_len))
        return false;
    yyjson_mut_doc_set_root(doc, root);
    size_t i, count;
    yyjson_val *name, *obj;
    yyjson_obj_foreach(input, i, count, name, obj) {
        if (!yyjson_is_obj(obj))
            continue;
        yyjson_mut_val *out = yyjson_mut_obj_add_obj(doc, root, yyjson_get_str(name));
        if (!out)
            return false;
        size_t j, fields;
        yyjson_val *key, *value;
        yyjson_obj_foreach(obj, j, fields, key, value) {
            if (yyjson_is_str(value) &&
                !yyjson_mut_obj_add_strn(doc, out, yyjson_get_str(key), yyjson_get_str(value), yyjson_get_len(value)))
                return false;
        }
        /* Every surviving device has an absent or exactly-zero lmt. */
        if (yyjson_equals_str(name, "device") && !yyjson_mut_obj_add_uint(doc, out, "lmt", 0))
            return false;
    }
    return true;
}

char *serialize_bid(const struct bid *bid, size_t *len)
{
    yyjson_mut_doc *doc = yyjson_mut_doc_new(NULL);
    char *json = NULL;
    if (doc && populate(doc, yyjson_doc_get_root(bid->doc), bid) && !pipeline_serialize_fail())
        json = yyjson_mut_write(doc, 0, len);
    yyjson_mut_doc_free(doc);
    return json;
}
