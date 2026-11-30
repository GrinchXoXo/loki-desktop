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
 * "Loki Voice" audio filter. Add it to a mic source: OBS then hears your Loki
 * voice, converted in Loki's cloud through the local "Loki for OBS" engine.
 *
 * The filter replaces the source's audio with converted audio or silence.
 * It never lets the original voice through (same rule as the Loki phone app):
 * not while starting, waking the GPU, reconnecting, out of minutes, or when the
 * engine isn't running. Disabling the filter is the only way to hear the raw mic.
 */

#include <obs-module.h>
#include <media-io/audio-io.h>
#include <util/bmem.h>
#include <plugin-support.h>

#include "loki-link.h"

OBS_DECLARE_MODULE()
OBS_MODULE_USE_DEFAULT_LOCALE(PLUGIN_NAME, "en-US")

#define MAX_BLOCK 8192

struct loki_filter {
	obs_source_t *context;
	struct loki_link *link;
	size_t channels;
	int16_t mono[MAX_BLOCK];
	int16_t conv[MAX_BLOCK];
	char voice_id[128];
};

static const char *loki_get_name(void *unused)
{
	UNUSED_PARAMETER(unused);
	return obs_module_text("LokiVoice");
}

static void loki_update(void *data, obs_data_t *settings)
{
	struct loki_filter *f = data;
	const char *voice = obs_data_get_string(settings, "voice_id");
	if (voice && *voice && strcmp(voice, f->voice_id) != 0) {
		snprintf(f->voice_id, sizeof(f->voice_id), "%s", voice);
		loki_link_set_voice(f->link, voice);
	}
}

static void *loki_create(obs_data_t *settings, obs_source_t *source)
{
	struct loki_filter *f = bzalloc(sizeof(*f));
	f->context = source;
	audio_t *audio = obs_get_audio();
	f->channels = audio_output_get_channels(audio);
	f->link = loki_link_create(audio_output_get_sample_rate(audio));
	loki_update(f, settings);
	return f;
}

static void loki_destroy(void *data)
{
	struct loki_filter *f = data;
	loki_link_destroy(f->link);
	bfree(f);
}

static struct obs_audio_data *loki_filter_audio(void *data, struct obs_audio_data *audio)
{
	struct loki_filter *f = data;
	size_t done = 0;
	while (done < audio->frames) {
		size_t n = audio->frames - done;
		if (n > MAX_BLOCK)
			n = MAX_BLOCK;
		/* down-mix to mono int16 for the engine */
		for (size_t i = 0; i < n; i++) {
			float acc = 0.0f;
			size_t used = 0;
			for (size_t c = 0; c < f->channels; c++) {
				const float *src = (const float *)audio->data[c];
				if (src) {
					acc += src[done + i];
					used++;
				}
			}
			float v = used ? acc / (float)used : 0.0f;
			v = v > 1.0f ? 1.0f : (v < -1.0f ? -1.0f : v);
			f->mono[i] = (int16_t)(v * 32767.0f);
		}
		loki_link_exchange(f->link, f->mono, f->conv, n);
		/* replace every channel with the converted (or silent) audio */
		for (size_t c = 0; c < f->channels; c++) {
			float *dst = (float *)audio->data[c];
			if (!dst)
				continue;
			for (size_t i = 0; i < n; i++)
				dst[done + i] = (float)f->conv[i] / 32768.0f;
		}
		done += n;
	}
	return audio;
}

static bool loki_refresh(obs_properties_t *props, obs_property_t *p, void *data)
{
	UNUSED_PARAMETER(props);
	UNUSED_PARAMETER(p);
	UNUSED_PARAMETER(data);
	return true; /* rebuild the properties: fresh status + voice list */
}

static obs_properties_t *loki_properties(void *data)
{
	struct loki_filter *f = data;
	obs_properties_t *props = obs_properties_create();

	char status[256] = "Your mic is muted until your Loki voice is ready.";
	if (f)
		loki_link_status(f->link, status, sizeof(status));
	obs_properties_add_text(props, "status", status, OBS_TEXT_INFO);

	obs_property_t *list = obs_properties_add_list(props, "voice_id", obs_module_text("Voice"),
							OBS_COMBO_TYPE_LIST, OBS_COMBO_FORMAT_STRING);
	char *json = f ? loki_link_voices_json(f->link) : NULL;
	obs_data_t *d = json ? obs_data_create_from_json(json) : NULL;
	obs_data_array_t *arr = d ? obs_data_get_array(d, "voices") : NULL;
	size_t count = arr ? obs_data_array_count(arr) : 0;
	for (size_t i = 0; i < count; i++) {
		obs_data_t *v = obs_data_array_item(arr, i);
		obs_property_list_add_string(list, obs_data_get_string(v, "name"), obs_data_get_string(v, "id"));
		obs_data_release(v);
	}
	if (!count)
		obs_property_list_add_string(list, obs_module_text("WaitingForVoices"), "");
	obs_data_array_release(arr);
	obs_data_release(d);
	bfree(json);

	obs_properties_add_button(props, "refresh", obs_module_text("RefreshStatus"), loki_refresh);
	obs_properties_add_text(props, "help", obs_module_text("Help"), OBS_TEXT_INFO);
	return props;
}

static struct obs_source_info loki_voice_filter = {
	.id = "loki_voice_filter",
	.type = OBS_SOURCE_TYPE_FILTER,
	.output_flags = OBS_SOURCE_AUDIO,
	.get_name = loki_get_name,
	.create = loki_create,
	.destroy = loki_destroy,
	.update = loki_update,
	.get_properties = loki_properties,
	.filter_audio = loki_filter_audio,
};

bool obs_module_load(void)
{
	obs_register_source(&loki_voice_filter);
	obs_log(LOG_INFO, "Loki Voice loaded (version %s)", PLUGIN_VERSION);
	return true;
}

void obs_module_unload(void)
{
	obs_log(LOG_INFO, "Loki Voice unloaded");
}
