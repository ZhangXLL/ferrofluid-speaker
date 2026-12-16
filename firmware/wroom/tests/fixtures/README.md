这两个legacy-bank夹具由firmware/ir_capacity/tests/legacy_fixture.c与原四槽库实现生成，
内容是测试构造的legacy0～legacy3和合成NEC帧，不是用户设备NVS备份。
run_capacity_host.cmd在独立构建目录用真实十六槽实现验证旧库只读加载、混合银行迁移、
第5/16条保存、重启、写失败/损坏与容量边界。
