if(CONFIG_FERROFLUID_IR_TEST_ENABLED OR CONFIG_FERROFLUID_IR_REMOTE_ENABLED)
    set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS
        "${CMAKE_CURRENT_LIST_DIR}/../config/ir-codes.json"
        "${CMAKE_CURRENT_LIST_DIR}/../tools/generate-ir-codes.py")
    execute_process(COMMAND "${PYTHON}" "${CMAKE_CURRENT_LIST_DIR}/../tools/generate-ir-codes.py"
        RESULT_VARIABLE ir_codes_result)
    if(NOT ir_codes_result EQUAL 0)
        message(FATAL_ERROR "Reviewed IR codebook validation failed")
    endif()
endif()

if(CONFIG_FERROFLUID_IR_TEST_ENABLED)
    idf_component_register(SRCS "ir_test_main.c" "infrared.c" "ir_frame.c" "ir_codes.c"
        PRIV_REQUIRES esp_driver_rmt esp_driver_gpio esp_timer esp_app_format
        INCLUDE_DIRS ".")
    return()
endif()

if(CONFIG_EXAMPLE_A2DP_SINK_USE_EXTERNAL_CODEC)
    set(EXTRA_COMPONENTS a2dp_sink_ext_codec_utils)
else()
    set(EXTRA_COMPONENTS a2dp_sink_int_codec_utils)
endif()

set(tts_sources)
if(CONFIG_FERROFLUID_IR_REMOTE_ENABLED)
    list(APPEND tts_sources "infrared.c" "ir_frame.c" "ir_codes.c" "ir_remote.c")
endif()
if(CONFIG_FERROFLUID_IR_LIBRARY_ENABLED)
    list(APPEND tts_sources "ir_library.c" "ir_library_service.c")
endif()
if(CONFIG_FERROFLUID_TTS_ENABLED)
    list(APPEND tts_sources "tts_spi_slave.c")
endif()
idf_component_register(SRCS "main.c" "uart_link.c" "avrcp_control.c" ${tts_sources}
                    PRIV_REQUIRES nvs_flash bt bt_app_core_utils bredr_app_common_utils a2dp_sink_common_utils
                    PRIV_REQUIRES esp_driver_uart esp_driver_rmt esp_app_format esp_timer
                    PRIV_REQUIRES ${EXTRA_COMPONENTS} audio_volume
                    PRIV_REQUIRES esp_driver_spi esp_driver_gpio ferrofluid_tts_common
                    INCLUDE_DIRS ".")
