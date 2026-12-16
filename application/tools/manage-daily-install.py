"""Explicit build, migration, update, rollback and health commands."""
import argparse
import json
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from gateway import daily_deployment as deploy

def main():
    p=argparse.ArgumentParser();p.add_argument('action',choices=('initialize','prepare-runtime','install-entries','build','verify','migrate','check','activate','rollback','backup','restore','health','stop','uninstall'))
    p.add_argument('--root',type=Path);p.add_argument('--source',type=Path);p.add_argument('--package',type=Path)
    p.add_argument('--python-source',type=Path);p.add_argument('--broker-source',type=Path)
    p.add_argument('--backup',type=Path)
    p.add_argument('--old-python',type=Path)
    p.add_argument('--legacy-password-file',type=Path);p.add_argument('--no-start',action='store_true');args=p.parse_args()
    try:
        if args.action=='initialize':result=dict(status='daily_install_initialized',root=str(deploy.initialize(args.root)))
        elif args.action=='prepare-runtime':result=deploy.prepare_runtime(args.root,args.python_source,args.broker_source,args.source)
        elif args.action=='install-entries':result=deploy.install_entries(args.root,args.source,args.old_python)
        elif args.action=='build':result=deploy.build(args.source,args.package)
        elif args.action=='verify':result=deploy.verify(args.package)
        elif args.action=='migrate':result=deploy.migrate(args.source,args.root,legacy_password_file=args.legacy_password_file)
        elif args.action=='check':result=deploy.check_release(args.package,args.root)
        elif args.action=='activate':result=deploy.activate(args.package,args.root,start=not args.no_start)
        elif args.action=='rollback':result=deploy.rollback(args.root,start=not args.no_start)
        elif args.action=='backup':result=deploy.backup_data(args.root)
        elif args.action=='restore':result=deploy.restore_data(args.backup,args.root)
        else:result=getattr(deploy,args.action)(args.root)
        print(json.dumps(result,ensure_ascii=False));return 0
    except Exception as error:
        code=str(error) if isinstance(error,deploy.PackageError) else 'daily_deployment_failed'
        print(json.dumps(dict(status='daily_deployment_failed',error=code),ensure_ascii=False));return 2

if __name__=='__main__':raise SystemExit(main())
