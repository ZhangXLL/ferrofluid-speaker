"""Build the pinned public S3 project plus fluid modes; no private config or flash."""
import argparse
import importlib.util
import json
from pathlib import Path
import shutil

ROOT=Path(__file__).resolve().parents[1]


def load(name,path):
    spec=importlib.util.spec_from_file_location(name,path)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    return module


def main():
    p=argparse.ArgumentParser()
    p.add_argument('--stage',required=True,type=Path);p.add_argument('--output',required=True,type=Path)
    p.add_argument('--vendor',type=Path,default=Path('D:/esp/esp_project/ferrofluid_speaker/managed_components'))
    p.add_argument('--voice-pipeline',action='store_true',help='Include accepted S3 output seam, diagnostics and software AES')
    args=p.parse_args();stage=args.stage.resolve();output=args.output.resolve()
    device=load('factory_device',ROOT/'tools/build-network-routes-device.py')
    builder=load('factory_builder',ROOT/'tools/check-auto-session-idf.py')
    fluid=load('factory_fluid',ROOT/'firmware/fluid_modes/integrate.py')
    if stage.exists() or output.exists():raise ValueError('factory_new_directories_required')
    if stage.parent!=device.STAGING or not stage.name.startswith('ferrofluid-network-device-') or not str(stage).isascii():
        raise ValueError('factory_stage_required')
    project=ROOT/'firmware/projects/s3'
    pins=json.loads((ROOT/'firmware/fluid_modes/source-pins.json').read_text('utf-8'))['public_project']
    vendor_pins=json.loads((project/'dependencies-manifest.json').read_text('utf-8'))
    rows=[];inputs={}
    for folder,entries,prefix in ((project,pins,''),(args.vendor,vendor_pins,'managed_components/')):
        for name,digest in entries.items():
            source=folder/name
            if builder.digest(source)!=digest:raise ValueError('factory_source_changed:'+name)
            inputs[prefix+name]=source.read_bytes()
            rows.append(builder.file_row(source,prefix+name,'pinned_public_project'))
    seed=inputs['sdkconfig.defaults'];baseline=device.parse_config(seed)
    secret_names=[k for k in baseline if k.startswith('CONFIG_FERROFLUID_') and any(x in k for x in
        ('PASSWORD','API_KEY','API_SECRET','APP_ID','WIFI_SSID','MQTT_USERNAME','MQTT_BROKER_URI'))]
    if any(baseline[k] not in ('""','n') for k in secret_names):raise ValueError('factory_seed_not_empty')
    changed=fluid.integrate(inputs)
    if args.voice_pipeline:
        voice=load('factory_voice',ROOT/'firmware/voice_pipeline/integrate.py')
        changed.update(voice.integrate(inputs|changed))
        # Remove dependent hardware choices so IDF derives the software AES configuration.
        aes={'MBEDTLS_HARDWARE_AES','MBEDTLS_AES_SOFT_FALLBACK','MBEDTLS_HARDWARE_GCM',
             'MBEDTLS_GCM_SUPPORT_NON_AES_CIPHER','MBEDTLS_AES_USE_INTERRUPT',
             'MBEDTLS_AES_INTERRUPT_LEVEL','MBEDTLS_AES_HW_SMALL_DATA_LEN_OPTIM'}
        lines=[line for line in seed.decode('utf-8').splitlines() if not any(
            line.startswith('CONFIG_'+name+'=') or line=='# CONFIG_'+name+' is not set' for name in aes)]
        seed=('\n'.join(lines)+'\n# CONFIG_MBEDTLS_HARDWARE_AES is not set\nCONFIG_FERROFLUID_AUDIO_LAB_OUTPUT=y\n').encode('utf-8')
        baseline=device.parse_config(seed)
        for path in (ROOT/'firmware/voice_pipeline').rglob('*'):
            if path.is_file() and '__pycache__' not in path.parts:
                rows.append(builder.file_row(path,'overlay/voice-pipeline/'+path.relative_to(ROOT/'firmware/voice_pipeline').as_posix(),'voice_pipeline'))
    for path in (ROOT/'firmware/fluid_modes').glob('*'):
        if path.suffix in ('.c','.h','.py','.json'):
            rows.append(builder.file_row(path,'overlay/fluid-modes/'+path.name,'fluid_modes'))
    stage.mkdir(parents=True)
    for name,raw in (inputs|changed).items():
        target=stage/name;target.parent.mkdir(parents=True,exist_ok=True);target.write_bytes(raw)
    (stage/'generated').mkdir();(stage/'generated/sdkconfig.public').write_bytes(seed)
    (stage/'public.defaults').write_bytes(seed)
    builder.write_json(stage/'source-manifest.json',dict(schema=1,files=rows))
    builder.write_json(stage/'required-main-dependencies.json',[])
    builder.write_json(stage/'fluid-modes-manifest.json',dict(schema=1,files={name:__import__('hashlib').sha256(raw).hexdigest() for name,raw in changed.items()}))
    device.VERSION='0.16.50-complete-voice' if args.voice_pipeline else '0.16.49-first-user-fluid-modes'
    result=builder.build(stage,1200,project_version=device.VERSION,required_config=device.REQUIRED_Y+device.REQUIRED_EXISTING)
    summary=device.build_summary(stage,result,baseline,builder)
    if summary.get('linked_firmware') is not True:raise ValueError('factory_link_failed')
    commands=json.loads((stage/'build/compile_commands.json').read_text('utf-8'))
    if not {'tuning_core.c','tuning_port.c'}<={Path(row['file']).name for row in commands}:
        raise ValueError('factory_fluid_modes_not_compiled')
    artifact=stage/'build/ferrofluid_speaker.bin'
    if b'FF_TUNE ' not in artifact.read_bytes():raise ValueError('factory_fluid_protocol_not_linked')
    if args.voice_pipeline:
        config=json.loads((stage/'build/config/sdkconfig.json').read_bytes())
        if config.get('FERROFLUID_AUDIO_LAB_OUTPUT') is not True or config.get('MBEDTLS_HARDWARE_AES') is not False:
            raise ValueError('factory_voice_configuration_invalid')
        import subprocess
        description=json.loads((stage/'build/project_description.json').read_bytes())
        nm=description['c_compiler'].replace('-gcc.exe','-nm.exe')
        symbols=subprocess.check_output([nm,'-C',str(stage/'build/ferrofluid_speaker.elf')])
        if b'ff_lab_s3_output_play' not in symbols or b'esp_aes_process_dma' in symbols:
            raise ValueError('factory_voice_link_invalid')
        manager=stage/'build/esp-idf/main/CMakeFiles/__idf_main.dir/tts_manager.c.obj'
        refs=subprocess.check_output([nm,'-u',str(manager)])
        if b'ff_lab_s3_output_play' not in refs or b' U tts_spi_play' in refs:
            raise ValueError('factory_voice_single_output_invalid')
    output.mkdir(parents=True);shutil.copyfile(artifact,output/'ferrofluid_speaker.bin')
    report=dict(schema=1,kind='factory_application_only',version=device.VERSION,application_offset='0x10000',
        sha256=builder.digest(artifact),bytes=artifact.stat().st_size,partition_sha256=device.PARTITION_SHA256,
        private_sdkconfig_read=False,contains_user_credentials=False,ir_capacity=16,manual_ir_management=True,
        source_manifest_sha256=builder.digest(stage/'source-manifest.json'),fluid_modes=True,
        voice_pipeline=args.voice_pipeline,software_aes=args.voice_pipeline,
        original_live_asr_generation_played_retained=True,
        fluid_modes_manifest_sha256=builder.digest(stage/'fluid-modes-manifest.json'),
        flashed=False,production_accepted=False)
    builder.write_json(output/'firmware-manifest.json',report)
    builder.write_json(stage/'factory-verification.json',summary)
    print(json.dumps(report))


if __name__=='__main__':main()
