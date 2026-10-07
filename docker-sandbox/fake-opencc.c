/* A stand-in libopencc.so.1.1 for the sandbox tests (built by the Dockerfile next to it, chosen with
 * LD_LIBRARY_PATH=/opt/votype-test/fake-opencc).
 *
 * It proves which text votype hands to its Traditional-to-Simplified converter: every input of
 * opencc_convert_utf8 is appended as one JSON string per line to $VOTYPE_FAKE_OPENCC_LOG (when set).
 * It converts with a tiny table only: 這個軟體們說 -> 这个软体们说; everything else passes unchanged.
 * VOTYPE_FAKE_OPENCC_MODE=open-fails makes opencc_open fail ((opencc_t)-1), as the real one does when
 * it cannot open its configuration.
 *
 * The C API is the one of OpenCC 1.1 (opencc.h): opencc_open, opencc_convert_utf8,
 * opencc_convert_utf8_free, opencc_close, opencc_error.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef void *opencc_t;

static const char *const TABLE[][2] = {
    {"這", "这"}, {"個", "个"}, {"軟", "软"}, {"體", "体"}, {"們", "们"}, {"說", "说"},
};
static const size_t TABLE_SIZE = sizeof(TABLE) / sizeof(TABLE[0]);
static int handle;

opencc_t opencc_open(const char *config) {
    (void)config;
    const char *mode = getenv("VOTYPE_FAKE_OPENCC_MODE");
    if (mode != NULL && strcmp(mode, "open-fails") == 0) {
        return (opencc_t)-1;
    }
    return &handle;
}

int opencc_close(opencc_t opencc) {
    (void)opencc;
    return 0;
}

const char *opencc_error(void) {
    return "fake libopencc";
}

static void log_input(const char *input, size_t length) {
    const char *path = getenv("VOTYPE_FAKE_OPENCC_LOG");
    if (path == NULL || *path == '\0') {
        return;
    }
    FILE *log = fopen(path, "a");
    if (log == NULL) {
        return;
    }
    fputc('"', log);
    for (size_t i = 0; i < length; i++) {
        unsigned char c = (unsigned char)input[i];
        if (c == '"' || c == '\\') {
            fputc('\\', log);
            fputc(c, log);
        } else if (c < 0x20) {
            fprintf(log, "\\u%04x", c);
        } else {
            fputc(c, log);
        }
    }
    fputs("\"\n", log);
    fclose(log);
}

char *opencc_convert_utf8(opencc_t opencc, const char *input, size_t length) {
    (void)opencc;
    if (length == (size_t)-1) {
        length = strlen(input);
    }
    log_input(input, length);
    char *output = malloc(length + 1); /* every table entry keeps its byte length */
    if (output == NULL) {
        return NULL;
    }
    size_t out = 0;
    for (size_t i = 0; i < length;) {
        size_t matched = 0;
        for (size_t t = 0; t < TABLE_SIZE && matched == 0; t++) {
            size_t size = strlen(TABLE[t][0]);
            if (i + size <= length && memcmp(input + i, TABLE[t][0], size) == 0) {
                memcpy(output + out, TABLE[t][1], size);
                matched = size;
            }
        }
        if (matched == 0) {
            output[out] = input[i];
            matched = 1;
        }
        out += matched;
        i += matched;
    }
    output[out] = '\0';
    return output;
}

void opencc_convert_utf8_free(char *str) {
    free(str);
}
