"""Изолированный Telegram и проверки для репетиции перехода контейнеров."""

import argparse
from contextlib import closing
import asyncio
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sqlite3
import sys
import time
from urllib.error import HTTPError
from urllib.request import urlopen


class Telegram(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers.get('Content-Length', 0)))
        method = self.path.rsplit('/', maxsplit=1)[-1].lower()
        if method == 'getupdates' and self.server.reject_polling:
            code, result = 503, {'ok': False, 'error_code': 503, 'description': 'synthetic polling failure'}
        else:
            if method == 'getupdates':
                time.sleep(0.25)
            replies = {
                'getupdates': [],
                'getme': {'id': 123456, 'is_bot': True, 'first_name': 'Fixture', 'username': 'fixture_bot'},
                'getmyname': {'name': 'Fixture'},
                'sendmessage': {'message_id': 1, 'date': int(time.time()), 'chat': {'id': 111, 'type': 'private'}},
            }
            code, result = 200, {'ok': True, 'result': replies.get(method, True)}
        payload = json.dumps(result).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def serve(port, reject_polling):
    with ThreadingHTTPServer(('127.0.0.1', port), Telegram) as server:
        server.reject_polling = reject_polling
        server.serve_forever()


async def sdo(action, user_id):
    sys.path.insert(0, str(Path.cwd()))
    from database import get_sdo_session, init_db, save_sdo_session, upsert_user
    from kapibara.features.sdo.accounts import decrypt, encrypt

    fixture = f'MoodleSessionFixture{user_id}'
    if action == 'initialize':
        await init_db()
        index_path = Path(os.environ['DATABASE_PATH']).with_suffix('.search.db')
        with closing(sqlite3.connect(index_path)) as index:
            index.execute('CREATE TABLE IF NOT EXISTS fixture_index(marker TEXT)')
            index.execute("INSERT INTO fixture_index VALUES ('synthetic')")
            index.commit()
    if action in ('initialize', 'add'):
        await upsert_user(user_id, 'fixture', 'Fixture')
        await save_sdo_session(user_id, encrypt(fixture), '2099-01-01 01:00:00', via='page')
    row = await get_sdo_session(user_id)
    if not row or row.get('status') != 'ok' or decrypt(row['cookie_enc']) != fixture or row.get('via') != 'page':
        raise SystemExit('Тестовый вход СДО не сохранился')


def snapshot(destination):
    main_db = Path(os.environ['DATABASE_PATH'])
    destination.mkdir()
    for path in (main_db, main_db.with_suffix('.search.db')):
        with (closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as source,
              closing(sqlite3.connect(destination / path.name)) as copy):
            source.backup(copy)
            if copy.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
                raise SystemExit('Проверка резервной SQLite не прошла')


def http_probe(port, status, commit):
    try:
        response = urlopen(f'http://127.0.0.1:{port}/ready', timeout=2)
    except HTTPError as error:
        response = error
    with response:
        if response.status != status:
            raise SystemExit(f'HTTP {response.status}, ожидался {status}')
        if status == 200:
            body = json.load(response)
            if body.get('ok') is not True or body.get('db') is not True or body.get('commit') != commit[:7]:
                raise SystemExit('Не подтверждён ожидаемый SHA в /ready')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest='mode', required=True)
    telegram = modes.add_parser('telegram')
    telegram.add_argument('port', type=int)
    telegram.add_argument('--reject-polling', action='store_true')
    check = modes.add_parser('http')
    check.add_argument('port', type=int)
    check.add_argument('status', type=int)
    check.add_argument('commit')
    backup = modes.add_parser('snapshot')
    backup.add_argument('destination', type=Path)
    auth = modes.add_parser('sdo')
    auth.add_argument('action', choices=('initialize', 'add', 'check'))
    auth.add_argument('user_id', type=int)
    args = parser.parse_args()
    if args.mode == 'telegram':
        serve(args.port, args.reject_polling)
    elif args.mode == 'http':
        http_probe(args.port, args.status, args.commit)
    elif args.mode == 'snapshot':
        snapshot(args.destination)
    else:
        asyncio.run(sdo(args.action, args.user_id))


if __name__ == '__main__':
    main()
