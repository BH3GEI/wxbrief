"""apikeys.json that an unclean restart left unreadable: the keys come back with the same ids (12-18)."""
import json, os, sys, tempfile
TMP = tempfile.mkdtemp()
os.environ['VAR'] = TMP
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'content'))
import apikeys  # noqa: E402

P = os.path.join(TMP, 'apikeys.json')
open(os.path.join(TMP, 'token'), 'w').write('legacytoken')

# first start: migrated from the token, with an id that depends on the token only
a = apikeys.ApiKeys()
k0 = a.list()[0]
assert k0['id'] == apikeys.legacy_id('legacytoken') and k0['name'] == '默认', k0
made = a.create('agent')
assert os.path.exists(P + '.bak')
ids = sorted(k['id'] for k in a.list())

# main file cut short: the backup brings every key back, same ids
open(P, 'w').write('')
b = apikeys.ApiKeys()
assert sorted(k['id'] for k in b.list()) == ids, b.list()
assert b.check('Bearer ' + made['key'])['id'] == made['id']

# main file gone: the same
os.remove(P)
assert sorted(k['id'] for k in apikeys.ApiKeys().list()) == ids

# both unreadable: kept for a look, and the 默认 key keeps its id
open(P, 'w').write('{"ke')
open(P + '.bak', 'w').write('')
c = apikeys.ApiKeys()
assert [k['id'] for k in c.list()] == [k0['id']], c.list()
assert any(n.startswith('apikeys.json.corrupt-') for n in os.listdir(TMP))
assert json.load(open(P))['keys'][0]['id'] == k0['id']
print('apikeys_test ok')
