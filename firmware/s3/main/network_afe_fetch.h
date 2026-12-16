#ifndef NETWORK_AFE_FETCH_H
#define NETWORK_AFE_FETCH_H
#include <stdbool.h>

typedef enum {
    NAF_FRAME, NAF_WAIT, NAF_UNAVAILABLE, NAF_PARTIAL, NAF_ERROR
} naf_result_t;
void naf_begin(void);
naf_result_t naf_result(bool available, int status);
const char *naf_failure(naf_result_t result);
#endif
