"""Self-owned I6 lifecycle fixture; no Agent, credentials, audio or devices."""
import json
import sys


def main():
    print(json.dumps(dict(mode='owned_lifecycle_fixture', status='fixture_ready')), flush=True)
    sys.stdin.readline()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
