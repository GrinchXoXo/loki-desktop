/*
Loki Voice for OBS
Copyright (C) 2026 Loki.io

This program is free software; you can redistribute it and/or modify
it under the terms of the GNU General Public License as published by
the Free Software Foundation; either version 2 of the License, or
(at your option) any later version.

This program is distributed in the hope that it will be useful,
but WITHOUT ANY WARRANTY; without even the implied warranty of
MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
GNU General Public License for more details.

You should have received a copy of the GNU General Public License along
with this program. If not, see <https://www.gnu.org/licenses/>
*/

/*
 * The plugin side of the local bridge (engine side: engine/loki_engine/bridge.py,
 * wire format: shared/protocol/obs-bridge.md). A background thread owns the
 * socket; the OBS audio thread only touches two ring buffers under a mutex.
 *
 * Mute rule: the audio thread gets converted audio or silence, never the input.
 * While disconnected both rings are emptied, so nothing stale can play later.
 */

#ifdef _WIN32
#define WIN32_LEAN_AND_MEAN
#include <winsock2.h>
#include <ws2tcpip.h>
typedef SOCKET loki_sock;
#define LOKI_BAD_SOCK INVALID_SOCKET
#define loki_close closesocket
#else
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <sys/select.h>
#include <sys/socket.h>
#include <unistd.h>
typedef int loki_sock;
#define LOKI_BAD_SOCK (-1)
#define loki_close close
#endif

#include <obs-module.h>
#include <util/bmem.h>
#include <util/dstr.h>
#include <util/platform.h>
#include <util/threading.h>

#include "loki-link.h"
#include "loki-ring.h"
#include "plugin-support.h"

enum { T_HELLO = 1, T_AUDIO = 2, T_STATUS = 3, T_AUDIO_OUT = 4, T_VOICES = 5, T_SET_VOICE = 6 };
#define HDR_SIZE 8
#define MAX_FRAME (1u << 20)

struct loki_link {
	uint32_t rate;
	pthread_t thread;
	bool thread_ok;
	volatile bool stop;
	os_event_t *wake;

	pthread_mutex_t lock; /* guards everything below */
	struct loki_ring tx, rx;
	bool connected;
	bool primed;
	char status[256];
	char *voices_json;
	char pending_voice[128];
};

static void set_status(struct loki_link *l, const char *text)
{
	pthread_mutex_lock(&l->lock);
	snprintf(l->status, sizeof(l->status), "%s", text);
	pthread_mutex_unlock(&l->lock);
}

static void set_connected(struct loki_link *l, bool on)
{
	pthread_mutex_lock(&l->lock);
	l->connected = on;
	l->primed = false;
	ring_clear(&l->tx);
	ring_clear(&l->rx);
	pthread_mutex_unlock(&l->lock);
}

/* ---- engine.json: where the engine listens -------------------------------- */

static bool read_engine_file(int *port, char *token, size_t token_size)
{
	char *path = NULL;
#ifdef _WIN32
	char *local = getenv("LOCALAPPDATA");
	if (!local)
		return false;
	struct dstr p = {0};
	dstr_printf(&p, "%s\\Loki\\engine.json", local);
	path = p.array;
#else
	char *home = getenv("HOME");
	if (!home)
		return false;
	struct dstr p = {0};
	dstr_printf(&p, "%s/.local/share/loki/engine.json", home);
	path = p.array;
#endif
	obs_data_t *d = obs_data_create_from_json_file(path);
	dstr_free(&p);
	if (!d)
		return false;
	*port = (int)obs_data_get_int(d, "port");
	snprintf(token, token_size, "%s", obs_data_get_string(d, "token"));
	obs_data_release(d);
	return *port > 0 && token[0];
}

/* ---- socket helpers ------------------------------------------------------- */

static bool send_all(loki_sock s, const uint8_t *p, size_t n)
{
	while (n) {
		int w = send(s, (const char *)p, (int)n, 0);
		if (w <= 0)
			return false;
		p += w;
		n -= (size_t)w;
	}
	return true;
}

static bool send_frame(loki_sock s, uint8_t type, const void *payload, uint32_t len)
{
	uint8_t hdr[HDR_SIZE] = {'L', 'K', type, 0, (uint8_t)len, (uint8_t)(len >> 8), (uint8_t)(len >> 16),
				 (uint8_t)(len >> 24)};
	return send_all(s, hdr, HDR_SIZE) && (!len || send_all(s, payload, len));
}

static bool send_json(loki_sock s, uint8_t type, obs_data_t *d)
{
	const char *json = obs_data_get_json(d);
	return send_frame(s, type, json, (uint32_t)strlen(json));
}

static loki_sock connect_engine(struct loki_link *l)
{
	int port = 0;
	char token[96] = {0};
	if (!read_engine_file(&port, token, sizeof(token))) {
		set_status(l, "Loki for OBS isn't running on this PC. Start it, then wait a few seconds. Your mic is muted.");
		return LOKI_BAD_SOCK;
	}
	loki_sock s = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
	if (s == LOKI_BAD_SOCK)
		return s;
	struct sockaddr_in a = {0};
	a.sin_family = AF_INET;
	a.sin_port = htons((uint16_t)port);
	a.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
	if (connect(s, (struct sockaddr *)&a, sizeof(a)) != 0) {
		loki_close(s);
		set_status(l, "Can't reach Loki for OBS (it may have closed). Start it again. Your mic is muted.");
		return LOKI_BAD_SOCK;
	}
	int one = 1;
	setsockopt(s, IPPROTO_TCP, TCP_NODELAY, (const char *)&one, sizeof(one));

	obs_data_t *hello = obs_data_create();
	obs_data_set_string(hello, "token", token);
	obs_data_set_string(hello, "version", PLUGIN_VERSION);
	obs_data_set_int(hello, "rate", l->rate);
	bool ok = send_json(s, T_HELLO, hello);
	obs_data_release(hello);
	if (!ok) {
		loki_close(s);
		return LOKI_BAD_SOCK;
	}
	return s;
}

/* ---- incoming frames ------------------------------------------------------ */

static void handle_frame(struct loki_link *l, uint8_t type, const uint8_t *p, uint32_t n)
{
	if (type == T_AUDIO_OUT) {
		pthread_mutex_lock(&l->lock);
		ring_push(&l->rx, (const int16_t *)p, n / 2);
		pthread_mutex_unlock(&l->lock);
	} else if (type == T_STATUS || type == T_VOICES) {
		char *json = bzalloc(n + 1);
		memcpy(json, p, n);
		if (type == T_STATUS) {
			obs_data_t *d = obs_data_create_from_json(json);
			if (d) {
				set_status(l, obs_data_get_string(d, "text"));
				obs_data_release(d);
			}
			bfree(json);
		} else {
			pthread_mutex_lock(&l->lock);
			bfree(l->voices_json);
			l->voices_json = json;
			pthread_mutex_unlock(&l->lock);
		}
	}
}

/* ---- the link thread -------------------------------------------------------- */

static void *link_thread(void *data)
{
	struct loki_link *l = data;
	os_set_thread_name("loki-voice-link");
	uint8_t *in = bmalloc(MAX_FRAME + HDR_SIZE);
	size_t in_len = 0;
	int16_t *out = bmalloc(sizeof(int16_t) * 48000);
	loki_sock s = LOKI_BAD_SOCK;

	while (!l->stop) {
		if (s == LOKI_BAD_SOCK) {
			s = connect_engine(l);
			if (s == LOKI_BAD_SOCK) {
				os_event_timedwait(l->wake, 1000);
				continue;
			}
			in_len = 0;
			set_connected(l, true);
			set_status(l, "Connected to Loki for OBS. Your mic stays muted until your Loki voice is ready.");
			obs_log(LOG_INFO, "connected to Loki for OBS");
		}

		bool ok = true;
		/* outgoing: mic audio gathered by the audio thread, and a voice change */
		char voice[128] = {0};
		pthread_mutex_lock(&l->lock);
		size_t n = ring_pop(&l->tx, out, 48000);
		if (l->pending_voice[0]) {
			snprintf(voice, sizeof(voice), "%s", l->pending_voice);
			l->pending_voice[0] = 0;
		}
		pthread_mutex_unlock(&l->lock);
		if (n)
			ok = send_frame(s, T_AUDIO, out, (uint32_t)(n * 2));
		if (ok && voice[0]) {
			obs_data_t *d = obs_data_create();
			obs_data_set_string(d, "voice_id", voice);
			ok = send_json(s, T_SET_VOICE, d);
			obs_data_release(d);
		}

		/* incoming: wait briefly for data */
		if (ok) {
			fd_set rd;
			FD_ZERO(&rd);
			FD_SET(s, &rd);
			struct timeval tv = {0, 4000};
			int r = select((int)s + 1, &rd, NULL, NULL, &tv);
			if (r < 0) {
				ok = false;
			} else if (r > 0) {
				int got = recv(s, (char *)in + in_len, (int)(MAX_FRAME + HDR_SIZE - in_len), 0);
				if (got <= 0) {
					ok = false;
				} else {
					in_len += (size_t)got;
					size_t off = 0;
					while (in_len - off >= HDR_SIZE) {
						const uint8_t *h = in + off;
						uint32_t len = (uint32_t)h[4] | ((uint32_t)h[5] << 8) | ((uint32_t)h[6] << 16) |
							       ((uint32_t)h[7] << 24);
						if (h[0] != 'L' || h[1] != 'K' || len > MAX_FRAME) {
							ok = false;
							break;
						}
						if (in_len - off < HDR_SIZE + len)
							break;
						handle_frame(l, h[2], h + HDR_SIZE, len);
						off += HDR_SIZE + len;
					}
					if (off) {
						memmove(in, in + off, in_len - off);
						in_len -= off;
					}
				}
			}
		}

		if (!ok) {
			loki_close(s);
			s = LOKI_BAD_SOCK;
			set_connected(l, false);
			set_status(l, "Lost Loki for OBS. Reconnecting... your mic is muted.");
			obs_log(LOG_WARNING, "lost connection to Loki for OBS");
		}
	}

	if (s != LOKI_BAD_SOCK)
		loki_close(s);
	bfree(in);
	bfree(out);
	return NULL;
}

/* ---- public API ------------------------------------------------------------- */

struct loki_link *loki_link_create(uint32_t sample_rate)
{
#ifdef _WIN32
	WSADATA wsa;
	WSAStartup(MAKEWORD(2, 2), &wsa);
#endif
	struct loki_link *l = bzalloc(sizeof(*l));
	l->rate = sample_rate;
	pthread_mutex_init(&l->lock, NULL);
	ring_init(&l->tx, sample_rate);     /* 1 s */
	ring_init(&l->rx, sample_rate * 2); /* 2 s */
	snprintf(l->status, sizeof(l->status), "Starting... your mic is muted.");
	os_event_init(&l->wake, OS_EVENT_TYPE_AUTO);
	l->thread_ok = pthread_create(&l->thread, NULL, link_thread, l) == 0;
	return l;
}

void loki_link_destroy(struct loki_link *l)
{
	if (!l)
		return;
	l->stop = true;
	os_event_signal(l->wake);
	if (l->thread_ok)
		pthread_join(l->thread, NULL);
	os_event_destroy(l->wake);
	ring_free(&l->tx);
	ring_free(&l->rx);
	bfree(l->voices_json);
	pthread_mutex_destroy(&l->lock);
	bfree(l);
#ifdef _WIN32
	WSACleanup();
#endif
}

void loki_link_exchange(struct loki_link *l, const int16_t *in, int16_t *out, size_t n)
{
	size_t got = 0;
	pthread_mutex_lock(&l->lock);
	if (l->connected) {
		ring_push(&l->tx, in, n);
		/* Small cushion: start playing once two blocks are queued, so thread
		 * timing never alternates audio and silence. Re-prime after a gap. */
		if (!l->primed && l->rx.len >= 2 * n)
			l->primed = true;
		if (l->primed) {
			got = ring_pop(&l->rx, out, n);
			if (got < n)
				l->primed = false;
		}
	}
	pthread_mutex_unlock(&l->lock);
	if (got < n)
		memset(out + got, 0, (n - got) * sizeof(int16_t)); /* silence, never the input */
	os_event_signal(l->wake);
}

void loki_link_status(struct loki_link *l, char *buf, size_t size)
{
	pthread_mutex_lock(&l->lock);
	snprintf(buf, size, "%s", l->status);
	pthread_mutex_unlock(&l->lock);
}

char *loki_link_voices_json(struct loki_link *l)
{
	char *copy = NULL;
	pthread_mutex_lock(&l->lock);
	if (l->voices_json)
		copy = bstrdup(l->voices_json);
	pthread_mutex_unlock(&l->lock);
	return copy;
}

void loki_link_set_voice(struct loki_link *l, const char *voice_id)
{
	if (!voice_id || !*voice_id)
		return;
	pthread_mutex_lock(&l->lock);
	snprintf(l->pending_voice, sizeof(l->pending_voice), "%s", voice_id);
	pthread_mutex_unlock(&l->lock);
	os_event_signal(l->wake);
}

bool loki_link_connected(struct loki_link *l)
{
	pthread_mutex_lock(&l->lock);
	bool c = l->connected;
	pthread_mutex_unlock(&l->lock);
	return c;
}
