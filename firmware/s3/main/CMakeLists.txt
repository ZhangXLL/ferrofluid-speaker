if(CONFIG_FERROFLUID_IR_TEST_ENABLED)
    # Standalone RMT test: no music/coil/voice/network tasks or private TTS config.
    idf_component_register(
        SRCS "ir_library_manager.c" "ir_test_main.c" "infrared.c" "ir_frame.c"
        INCLUDE_DIRS "."
        PRIV_REQUIRES freertos esp_driver_rmt esp_driver_gpio esp_timer esp_app_format
    )
    return()
endif()

set(main_priv_requires
    ff_audio_lab
    # Also declare in the early dependency scan (before sdkconfig is loaded).
    esp_driver_rmt
    esp_app_format
    esp_driver_ledc
    esp_driver_gpio
    esp_driver_i2s
    esp_driver_uart
    esp_driver_pcnt
    esp_timer
    esp_event
    esp_netif
    esp_wifi
    esp_http_server
    protocomm
    esp_https_server
    esp-tls
    espressif__mdns
    espressif__esp-dsp
    espressif__esp-sr
    espressif__mqtt
    lwip
    espressif__esp_websocket_client
    espressif__cjson
    mbedtls
    esp_driver_spi
    ferrofluid_tts_common
)

set(wifi_manager_source)
if(CONFIG_FERROFLUID_MQTT_ENABLED OR CONFIG_FERROFLUID_TTS_ENABLED)
    list(APPEND wifi_manager_source "runtime_memory_diag.c")
endif()
if(CONFIG_FERROFLUID_VOICE_SR_TEST_ENABLED)
    list(APPEND main_priv_requires espressif__esp-sr)
    list(APPEND wifi_manager_source "voice_pcm_stream.c")
endif()

if(CONFIG_FERROFLUID_WIFI_ENABLED)
    if(CONFIG_FERROFLUID_PROVISIONING_ENABLED)
        list(APPEND wifi_manager_source "wifi_provision.c" "wifi_credentials.c")
    else()
        list(APPEND wifi_manager_source "wifi_manager.c")
    endif()
endif()

if(CONFIG_FERROFLUID_HTTP_STATUS_ENABLED)
    list(APPEND wifi_manager_source "http_status.c")
endif()

set(provision_assets)
if(CONFIG_FERROFLUID_PROVISIONING_ENABLED)
    list(APPEND main_priv_requires espressif__cjson)
    list(APPEND provision_assets "provision.html")
endif()

set(command_sources)
if(CONFIG_FERROFLUID_AI_DIALOG_ENABLED)
    list(APPEND command_sources "dialog_session.c")
    if(CONFIG_FERROFLUID_AUTO_SESSION_ENABLED)
        list(APPEND command_sources "auto_session.c")
    endif()
    if(CONFIG_FERROFLUID_PLAYBACK_GROUP_ENABLED)
        list(APPEND command_sources "playback_group.c")
    endif()
endif()
if(CONFIG_FERROFLUID_AI_ASR_TEST_ENABLED)
    list(APPEND command_sources "asr_capture.c" "asr_capture_core.c")
endif()
if(CONFIG_FERROFLUID_IR_LIBRARY_ENABLED)
    list(APPEND command_sources "ir_library_manager.c")
endif()
if(CONFIG_FERROFLUID_IR_LIBRARY_ENABLED)
    list(APPEND command_sources "ir_library_manager.c")
endif()
if(CONFIG_FERROFLUID_MQTT_ENABLED OR CONFIG_FERROFLUID_TTS_ENABLED)
    list(APPEND command_sources "network_clock.c")
endif()
if(CONFIG_FERROFLUID_TTS_ENABLED)
    list(APPEND command_sources "tts_manager.c" "tts_codec.c" "tts_spi.c")
endif()
if(CONFIG_FERROFLUID_COMMAND_DISPATCH_ENABLED)
    list(APPEND command_sources "command_dispatcher.c")
endif()
if(CONFIG_FERROFLUID_MQTT_ENABLED)
    list(APPEND command_sources "mqtt_manager.c" "mqtt_command_codec.c")
    if(CONFIG_FERROFLUID_NETWORK_CONFIG_ENABLED)
        list(APPEND command_sources "network_config.c" "network_config_diag.c")
    endif()
    list(APPEND main_priv_requires espressif__mqtt espressif__cjson mbedtls lwip)
endif()
if(CONFIG_FERROFLUID_DEVICE_BRIDGE_ENABLED OR CONFIG_FERROFLUID_IR_BACKEND_ENABLED)
    set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS
        "${CMAKE_CURRENT_LIST_DIR}/../config/device-catalog.json"
        "${CMAKE_CURRENT_LIST_DIR}/../tools/device_catalog.py"
        "${CMAKE_CURRENT_LIST_DIR}/../tools/generate-device-catalog.py")
    execute_process(COMMAND "${PYTHON}" "${CMAKE_CURRENT_LIST_DIR}/../tools/generate-device-catalog.py"
        RESULT_VARIABLE catalog_result)
    if(NOT catalog_result EQUAL 0)
        message(FATAL_ERROR "授权设备目录生成失败")
    endif()
endif()
if(CONFIG_FERROFLUID_DEVICE_BRIDGE_ENABLED)
    list(APPEND command_sources "device_bridge.c")
endif()
if(CONFIG_FERROFLUID_HA_DISCOVERY_ENABLED)
    list(APPEND command_sources "ha_discovery.c")
endif()

list(APPEND command_sources "network_binding_https.c" "network_binding_nvs.c" "network_binding_protocomm.c" "network_binding_routes.c" "network_binding_route_sha.c" "network_binding_store.c" "network_device_identity.c" "network_device_identity_nvs.c" "network_pairing_runtime.c" "network_bootstrap.c" "network_broker_device.c" "network_wake.c" "network_auto_session.c" "network_capture_ports.c" "network_afe_fetch.c" "auto_session_json.c" "network_user_settings.c" "network_manual_ir.c")
idf_component_register(
    SRCS
        "main.c"
        "actuator_test.c"
        "system_state.c"
        "ferrofluid_driver.c"
        "ferrofluid_control.c" "tuning_core.c" "tuning_port.c" "tuning_network.c"
        "ferrofluid_envelope.c"
        "audio_analyzer.c"
        "audio_time_domain.c"
        "audio_input_i2s.c"
        "voice_mic_i2s.c"
        "voice_sr_test.c"
        "voice_command_dispatch.c"
        "device_catalog.c"
        "uart_link.c"
        ${wifi_manager_source}
        ${command_sources}
    INCLUDE_DIRS "."
    EMBED_TXTFILES ${provision_assets}
    PRIV_REQUIRES ${main_priv_requires}
    REQUIRES
        freertos
        nvs_flash
)

target_link_libraries(${COMPONENT_LIB} INTERFACE "-Wl,--wrap=sr_rb_read")
