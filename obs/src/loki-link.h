/* Loki Voice for OBS: connection to the local "Loki for OBS" engine. */
#pragma once
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

struct loki_link;

/* Starts the background thread that (re)connects to the engine on 127.0.0.1. */
struct loki_link *loki_link_create(uint32_t sample_rate);
void loki_link_destroy(struct loki_link *link);

/* Audio thread: hand the mic (mono int16) to the engine and take back converted
 * audio. Writes exactly `n` samples to `out`: converted voice, or silence when
 * nothing converted is ready. Never blocks on the network. */
void loki_link_exchange(struct loki_link *link, const int16_t *in, int16_t *out, size_t n);

/* UI: current status line (copy into buf), voices as JSON {"voices":[...],"selected":id}. */
void loki_link_status(struct loki_link *link, char *buf, size_t size);
char *loki_link_voices_json(struct loki_link *link); /* bfree() the result; NULL if none yet */
void loki_link_set_voice(struct loki_link *link, const char *voice_id);
bool loki_link_connected(struct loki_link *link);

#ifdef __cplusplus
}
#endif
