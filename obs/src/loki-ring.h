/* Tiny int16 ring buffer for Loki Voice (not thread-safe: callers hold a mutex). */
#pragma once
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

struct loki_ring {
	int16_t *buf;
	size_t cap, head, len; /* head = index of the oldest sample */
};

static inline void ring_init(struct loki_ring *r, size_t cap)
{
	r->buf = calloc(cap, sizeof(int16_t));
	r->cap = r->buf ? cap : 0;
	r->head = r->len = 0;
}

static inline void ring_free(struct loki_ring *r)
{
	free(r->buf);
	r->buf = NULL;
	r->cap = r->head = r->len = 0;
}

static inline void ring_clear(struct loki_ring *r)
{
	r->head = r->len = 0;
}

/* Appends n samples; when full, the oldest samples are dropped. */
static inline void ring_push(struct loki_ring *r, const int16_t *src, size_t n)
{
	if (!r->cap)
		return;
	if (n > r->cap) {
		src += n - r->cap;
		n = r->cap;
	}
	size_t over = r->len + n > r->cap ? r->len + n - r->cap : 0;
	r->head = (r->head + over) % r->cap;
	r->len -= over;
	size_t tail = (r->head + r->len) % r->cap;
	size_t first = n < r->cap - tail ? n : r->cap - tail;
	memcpy(r->buf + tail, src, first * sizeof(int16_t));
	memcpy(r->buf, src + first, (n - first) * sizeof(int16_t));
	r->len += n;
}

/* Pops up to n samples into dst; returns how many were copied. */
static inline size_t ring_pop(struct loki_ring *r, int16_t *dst, size_t n)
{
	if (n > r->len)
		n = r->len;
	size_t first = n < r->cap - r->head ? n : r->cap - r->head;
	memcpy(dst, r->buf + r->head, first * sizeof(int16_t));
	memcpy(dst + first, r->buf, (n - first) * sizeof(int16_t));
	r->head = (r->head + n) % (r->cap ? r->cap : 1);
	r->len -= n;
	return n;
}
