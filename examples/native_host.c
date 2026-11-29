/* Standalone host for moving_average_strategy() with its default parameters.
 * Read manifest.json before adapting this to another graph: fields = [close],
 * trace nodes = [close, rolling_mean(20), crosses_above, cooldown(2)].
 * No Python runtime, C++ STL objects or allocator ownership cross the ABI.
 */
#include "strategy.h"
#include <stdio.h>
#include <stdlib.h>

int main(void) {
    void* engine = sd_create();
    if (!engine || sd_abi_version() != 1) return 2;
    sd_value input[1], trace[4];
    for (int i = 0; i <= 20; ++i) {
        input[0].value = i == 20 ? 101.0 : 100.0;
        input[0].valid = 1;
        if (sd_step(engine, 7, 1, i, i, i, input, 1, trace, 4)) {
            fprintf(stderr, "%s\n", sd_error(engine));
            sd_destroy(engine);
            return 3;
        }
        if ((i < 19 && trace[1].valid) || (i == 19 && (!trace[1].valid || trace[1].value != 100.0)) ||
            (i == 20 && (!trace[1].valid || trace[1].value != 100.05 || !trace[3].valid || trace[3].value != 1.0))) {
            sd_destroy(engine);
            return 4;
        }
    }
    size_t size = 0;
    if (sd_snapshot(engine, NULL, 0, &size)) { sd_destroy(engine); return 5; }
    char* state = (char*)malloc(size);
    void* restored = sd_create();
    if (!state || !restored || sd_snapshot(engine, state, size, &size) || sd_restore(restored, state, size)) {
        free(state); sd_destroy(engine); sd_destroy(restored); return 6;
    }
    free(state);
    input[0].value = 102.0;
    sd_value other[4];
    if (sd_step(engine, 7, 1, 21, 21, 21, input, 1, trace, 4) ||
        sd_step(restored, 7, 1, 21, 21, 21, input, 1, other, 4)) {
        sd_destroy(engine); sd_destroy(restored); return 7;
    }
    for (int i = 0; i < 4; ++i) {
        if (trace[i].valid != other[i].valid || (trace[i].valid && trace[i].value != other[i].value)) {
            sd_destroy(engine); sd_destroy(restored); return 8;
        }
    }
    puts("Standalone C host: golden outputs and snapshot replay passed");
    sd_destroy(engine);
    sd_destroy(restored);
    return 0;
}
