"""Private one-request stdlib transport. Never prints exceptions or credentials.

Parent owns the absolute deadline and kills/waits this process, including when
platform DNS/TLS cannot be interrupted by a socket timeout. Not an Agent.
"""
import http.client
import json
import sys


def main():
    try:
        raw = sys.stdin.buffer.read(131073)
        if len(raw) > 131072:
            return 2
        request = json.loads(raw)
        body = request['body']
        if (body.get('model') != 'deepseek-flash' or set(body) != {
                'model', 'messages', 'max_tokens', 'thinking', 'stream'}
                or body['thinking'] != {'type': 'disabled'} or body['stream'] is not False
                or type(body['max_tokens']) is not int or not 1 <= body['max_tokens'] <= 2048):
            return 2
        conn = http.client.HTTPSConnection('api.deepseek.com', timeout=min(45, request['timeout']))
        try:
            conn.request('POST', '/chat/completions', json.dumps(body, ensure_ascii=False).encode(),
                {'Authorization': 'Bearer ' + request['key'], 'Content-Type': 'application/json',
                 'Accept': 'application/json', 'Connection': 'close'})
            response = conn.getresponse()
            if response.status != 200 or response.getheader('Content-Type', '').split(';')[0] != 'application/json':
                return 2
            data = response.read(262145)
            if len(data) > 262144:
                return 2
            # Pass the raw JSON value for strict parent validation (duplicate
            # fields/NaN are rejected there); do not normalize the response.
            sys.stdout.buffer.write(b'{"status":200,"body":' + data + b'}')
            sys.stdout.buffer.flush()
            return 0
        finally:
            conn.close()
    except BaseException:
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
