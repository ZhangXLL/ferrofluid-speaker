"""Explicit offline managed Broker preparation; never starts a Broker."""
import argparse
import json
from pathlib import Path


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--prepare',action='store_true',help='Generate a new candidate only; does not deploy')
    parser.add_argument('--root',type=Path)
    parser.add_argument('--host-id')
    parser.add_argument('--device-id')
    parser.add_argument('--binding-epoch',type=int)
    parser.add_argument('--tls-name')
    parser.add_argument('--bind-ip')
    parser.add_argument('--port',type=int,default=8883)
    args=parser.parse_args(argv)
    if not args.prepare:
        result=dict(status='production_blocked',mode='managed_broker_candidate',
            reason='explicit_prepare_and_project_identity_required',passed=True,
            production_accepted=False,services_started=0,services_contacted=0,device_actions=0,paid_calls=0)
    else:
        required=(args.root,args.host_id,args.device_id,args.binding_epoch,args.tls_name,args.bind_ip)
        if any(value is None for value in required):
            parser.error('--prepare requires --root --host-id --device-id --binding-epoch --tls-name --bind-ip')
        try:
            from .network_broker import create_candidate
            candidate=create_candidate(args.root,host_id=args.host_id,device_id=args.device_id,
                binding_epoch=args.binding_epoch,tls_name=args.tls_name,bind_ip=args.bind_ip,port=args.port)
            result=dict(candidate.public_status(),passed=True,device_actions=0,paid_calls=0)
        except Exception:
            # Local utility failures can contain private file content.
            result=dict(status='candidate_prepare_failed',passed=False,
                reason='check_new_project_inputs_and_owned_local_password_tool',
                production_accepted=False,services_started=0,services_contacted=0,device_actions=0,paid_calls=0)
    print(json.dumps(result,ensure_ascii=False))
    return 0 if result['passed'] else 1


if __name__=='__main__':raise SystemExit(main())
