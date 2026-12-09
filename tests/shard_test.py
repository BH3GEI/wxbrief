#!/usr/bin/env python3
"""WeChat ingest across message_N.db shards (each shard numbers local_id from 1), incl. upgrading a store written
before per-shard progress: rows from message_1.db stored under their raw local_id are re-keyed, not stored twice,
and history found late is kept out of after_id pulls.

Run from the repo root:  python tests/shard_test.py
"""
import hashlib, os, shutil, sqlite3, sys, tempfile, time

HERE = os.path.dirname(os.path.abspath(__file__))
TMP = tempfile.mkdtemp(prefix='wxb_shard_')
XW = os.path.join(TMP, 'xwechat_files')
STORE = os.path.join(XW, 'wxid_test0001_ab12', 'db_storage')
os.environ.update(VAR=os.path.join(TMP, 'var'), WORK=os.path.join(TMP, 'work'), WECHAT_DIR=XW)
for d in (os.environ['VAR'], STORE + '/message', STORE + '/contact'):
    os.makedirs(d, exist_ok=True)
sys.path.insert(0, os.path.join(HERE, '..', 'content'))

import ctx, wxdb, wechat  # noqa: E402

wxdb.decrypt_to = lambda src, key, dst: shutil.copyfile(src, dst)


class FakeKeys:
    state = 'ok'

    def key_for(self, path):
        return b'k' * 32


A, B = 'a@chatroom', 'b@chatroom'
NOW = int(time.time())
OLD = NOW - 10 * 86400


def tbl(chat):
    return 'Msg_' + hashlib.md5(chat.encode()).hexdigest()


def shard_db(n, chats):
    """chats: {chat: [(local_id, ts), ...]}; server_id = n*1000 + local_id."""
    m = sqlite3.connect(f'{STORE}/message/message_{n}.db')
    m.execute('create table if not exists Name2Id(rowid integer primary key, user_name text)')
    for chat, msgs in chats.items():
        m.execute('insert or ignore into Name2Id(user_name) select ? where not exists '
                  '(select 1 from Name2Id where user_name=?)', (chat, chat))
        m.execute(f'create table if not exists {tbl(chat)}(local_id integer primary key, server_id int, local_type int, '
                  'real_sender_id int, create_time int, message_content blob, packed_info_data blob)')
        m.executemany(f'insert into {tbl(chat)} values (?,?,1,0,?,?,null)',
                      [(lid, n * 1000 + lid, ts, f'wxid_x:\n{chat} s{n} #{lid}') for lid, ts in msgs])
    m.commit(); m.close()


def stored(chat):
    c = ctx.db()
    r = c.execute('select local_id, text, backfill from msgs where chat=? order by ts, local_id', (chat,)).fetchall()
    c.close()
    return [tuple(x) for x in r]


def test_upgrade():
    c = sqlite3.connect(STORE + '/contact/contact.db')
    c.executescript('create table contact(username text, remark text, nick_name text, alias text, local_type int);'
                    'create table stranger(username text, nick_name text);')
    c.commit(); c.close()
    shard_db(0, {A: [(i, OLD + i) for i in range(1, 6)]})
    shard_db(1, {A: [(i, OLD + 100 + i) for i in range(1, 4)], B: [(1, OLD + 1), (2, OLD + 2), (3, NOW - 60), (4, NOW - 30)]})

    # the store as the single-high-water-mark version left it: A read from shard 0 (1..5); shard 1's A rows skipped
    # (local_id <= 5); B, only in shard 1, stored under raw local_ids 1..4
    ctx.init_store()
    c = ctx.db()
    rows = [(A, i, i, OLD + i, f'{A} s0 #{i}') for i in range(1, 6)]
    rows += [(B, i, 1000 + i, ts, f'{B} s1 #{i}') for i, ts in [(1, OLD + 1), (2, OLD + 2), (3, NOW - 60), (4, NOW - 30)]]
    c.executemany("insert into msgs(chat, local_id, server_id, ts, type, sender, text) values(?,?,?,?,1,'x',?)", rows)
    c.executemany('insert into chats(chat, name, last_local) values(?,?,?)', [(A, A, 5), (B, B, 4)])
    c.execute("insert into kv values('res_version', ?)", (wechat.RES_VERSION,))
    c.commit(); c.close()

    assert wechat.ingest(FakeKeys()) == 3, 'only the three skipped shard-1 rows of A are new'
    a, b = stored(A), stored(B)
    assert len(a) == 8 and len({x[1] for x in a}) == 8, a
    assert [x[2] for x in a if ' s1 ' in x[1]] == [1, 1, 1], f'late history must be backfill=1: {a}'
    assert len(b) == 4, f'B stored twice: {b}'
    assert [x[0] for x in b] == [(1 << 32) | i for i in range(1, 5)], f'B not re-keyed: {b}'
    print('upgrade: shard-1 history recovered, no duplicates, kept out of after_id OK')

    assert wechat.ingest(FakeKeys()) == 0
    shard_db(1, {B: [(5, NOW)]})
    shard_db(0, {A: [(6, NOW)]})
    assert wechat.ingest(FakeKeys()) == 2
    assert stored(B)[-1] == ((1 << 32) | 5, f'{B} s1 #5', 0), stored(B)
    assert stored(A)[-1] == (6, f'{A} s0 #6', 0), stored(A)
    print('new messages in both shards after the upgrade OK')


def test_fresh():
    c = ctx.db()
    for t in ('msgs', 'chats', 'chat_shards', 'kv'):
        c.execute(f'delete from {t}')
    c.commit(); c.close()
    assert wechat.ingest(FakeKeys()) == 14
    assert len(stored(A)) == 9 and len(stored(B)) == 5
    assert not any(x[2] for x in stored(A) + stored(B)), 'fresh install: nothing is late history'
    print('fresh install reads every shard OK')


if __name__ == '__main__':
    try:
        test_upgrade()
        test_fresh()
        print('ALL SHARD CHECKS PASSED')
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
