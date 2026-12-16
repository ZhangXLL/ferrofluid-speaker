file(TO_CMAKE_PATH "$ENV{IDF_PATH}/examples/bluetooth/bluedroid/classic_bt/common/a2dp_utils/include" A2DP_UTILS_INCLUDE_DIR)

set(prompt_sources)
set(prompt_assets)
if(CONFIG_FERROFLUID_LOCAL_PROMPT_ENABLED)
    list(APPEND prompt_sources "audio_sink_service_prompt.c")
    list(APPEND prompt_assets "assets/wozai.pcm")
endif()

idf_component_register(SRCS "a2dp_sink_int_codec_utils.c"
                            "audio_sink_service_idle.c"
                            "audio_sink_service_i2s.c"
                            "audio_sink_service_dac.c"
                            ${prompt_sources}
                    EMBED_FILES ${prompt_assets}
                    PRIV_REQUIRES esp_driver_i2s bt esp_ringbuf esp_driver_dac esp_timer audio_volume
                    REQUIRES ferrofluid_tts_common
                    INCLUDE_DIRS "."
                    PRIV_INCLUDE_DIRS "${A2DP_UTILS_INCLUDE_DIR}")
