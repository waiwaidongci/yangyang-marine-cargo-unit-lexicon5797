"""Merge two staged correction packets into one audited publication."""
import json

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import journal, postings

DEFAULT_REASON = 'merge two correction notices'


def setup(db):
    db.execute('''CREATE TABLE IF NOT EXISTS merge_event(
        merge TEXT PRIMARY KEY, digest TEXT NOT NULL UNIQUE,
        version INTEGER NOT NULL UNIQUE REFERENCES activation_event(version),
        reason TEXT NOT NULL, result TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    ) WITHOUT ROWID''')
    db.execute('''CREATE TABLE IF NOT EXISTS merge_source(
        merge TEXT NOT NULL REFERENCES merge_event(merge),
        packet TEXT NOT NULL REFERENCES intake(packet), position INTEGER NOT NULL,
        PRIMARY KEY(merge,packet), UNIQUE(packet)
    ) WITHOUT ROWID''')
    db.execute('''CREATE TABLE IF NOT EXISTS merge_decision(
        merge TEXT NOT NULL REFERENCES merge_event(merge),
        record TEXT NOT NULL,
        adopted TEXT NOT NULL REFERENCES intake(packet),
        shelved TEXT NOT NULL REFERENCES intake(packet),
        PRIMARY KEY(merge,record)
    ) WITHOUT ROWID''')


def inputs(data):
    merge_id = journal.identifier(data.get('merge'), 'merge')
    packets = data.get('packets')
    if not isinstance(packets, list) or len(packets) != 2:
        raise ValueError('packets must name exactly two staged packets')
    packets = [journal.identifier(packet, 'packet') for packet in packets]
    if packets[0] == packets[1]:
        raise ValueError('packets must name two distinct packets')
    resolutions = data.get('resolutions', {})
    if not isinstance(resolutions, dict):
        raise ValueError('resolutions must be a JSON object of record to adopted packet')
    adopted = {}
    for record, packet in resolutions.items():
        adopted[journal.identifier(record, 'record')] = journal.identifier(packet, 'packet')
    return merge_id, packets, adopted


def ensure_unmerged(db, packet):
    packet = journal.identifier(packet, 'packet')
    row = db.execute('SELECT merge FROM merge_source WHERE packet=?', (packet,)).fetchone()
    if row:
        raise ServiceError(409, 'already_merged',
                           f"Packet is already published through merge {row['merge']}")


def plan(packets, mutations, resolutions):
    variants = {}
    for packet in packets:
        for row in mutations[packet]:
            variants.setdefault(row['record'], {})[packet] = (row['operation'], row['payload'])
    conflicts = sorted(record for record, per in variants.items()
                       if len(per) == 2 and len(set(per.values())) > 1)
    missing = [record for record in conflicts if record not in resolutions]
    if missing:
        raise ServiceError(409, 'merge_conflict',
                           'Adopt one source for each conflicting record: ' + ', '.join(missing))
    unknown = sorted(record for record in resolutions if record not in conflicts)
    if unknown:
        raise ValueError('resolutions name records without a conflict: ' + ', '.join(unknown))
    for record in conflicts:
        if resolutions[record] not in packets:
            raise ValueError(f'resolution for {record} must adopt one of the merged packets')
    entries, decisions, seen = [], [], set()
    for packet in packets:
        for row in mutations[packet]:
            record = row['record']
            if record in seen:
                continue
            seen.add(record)
            if record in resolutions:
                adopted = resolutions[record]
                operation, payload = variants[record][adopted]
                entries.append((record, operation, payload, adopted))
                decisions.append({'record': record, 'adopted': adopted,
                                  'shelved': packets[1] if adopted == packets[0] else packets[0]})
            else:
                entries.append((record, row['operation'], row['payload'], packet))
    return entries, decisions


def merge(db, data):
    merge_id, packets, resolutions = inputs(data)
    expected = journal.integer(data.get('expected_version'), 0, journal.MAX_SEQUENCE, 'expected_version')
    reason = journal.text(data.get('reason') or DEFAULT_REASON, 'reason')
    digest = payload_hash({'packets': packets, 'resolutions': resolutions})
    old = db.execute('SELECT digest,result FROM merge_event WHERE merge=?', (merge_id,)).fetchone()
    if old:
        if old['digest'] != digest:
            raise ServiceError(409, 'merge_reused', 'Merge identifier is bound to a different decision')
        return {**json.loads(old['result']), 'created': False}
    if db.execute('SELECT 1 FROM merge_event WHERE digest=?', (digest,)).fetchone():
        raise ServiceError(409, 'merge_reused', 'The same two packets are already merged')
    if db.execute('SELECT 1 FROM intake WHERE packet=?', (merge_id,)).fetchone():
        raise ServiceError(409, 'merge_reused', 'Merge identifier is already bound to staged evidence')
    mutations = {}
    for packet in packets:
        item = journal.get(db, packet)
        if item['accepted'] == 0:
            raise ServiceError(409, 'empty_publication', f'Packet {packet} has no accepted changes')
        if db.execute('SELECT 1 FROM activation_event WHERE packet=?', (packet,)).fetchone():
            raise ServiceError(409, 'already_published', f'Packet {packet} is already published')
        ensure_unmerged(db, packet)
        mutations[packet] = db.execute(
            'SELECT record,operation,payload FROM packet_mutation WHERE packet=? ORDER BY position',
            (packet,)).fetchall()
    entries, decisions = plan(packets, mutations, resolutions)
    db.execute('INSERT INTO intake(packet,source,digest,accepted,rejected) VALUES(?,?,?,?,0)',
               (merge_id, reason, digest, len(entries)))
    for position, (record, operation, payload, _source) in enumerate(entries, 1):
        db.execute('INSERT INTO packet_mutation VALUES(?,?,?,?,?)',
                   (merge_id, position, record, operation, payload))

    def materialize(connection, version, previous, packet, restored):
        return postings.materialize_merged(connection, version, previous, entries)

    outcome = journal.activate(db, {'packet': merge_id, 'expected_version': expected, 'reason': reason},
                               materialize)
    adopted = [{'record': item['record'], 'packet': item['adopted']} for item in decisions]
    shelved = [{'record': item['record'], 'packet': item['shelved']} for item in decisions]
    result = {'merge': merge_id, 'version': outcome['version'],
              'previous_version': outcome['previous_version'], 'packets': packets,
              'adopted': adopted, 'shelved': shelved, 'digest': digest,
              'record_count': outcome['record_count'], 'changes': outcome['changes']}
    db.execute('INSERT INTO merge_event(merge,digest,version,reason,result) VALUES(?,?,?,?,?)',
               (merge_id, digest, outcome['version'], reason, encode(result)))
    for position, packet in enumerate(packets, 1):
        db.execute('INSERT INTO merge_source VALUES(?,?,?)', (merge_id, packet, position))
    for item in decisions:
        db.execute('INSERT INTO merge_decision VALUES(?,?,?,?)',
                   (merge_id, item['record'], item['adopted'], item['shelved']))
    return {**result, 'created': True}


def decision_report(db, data):
    merge_id = data.get('merge')
    version = data.get('version')
    if (merge_id is None) == (version is None):
        raise ValueError('provide exactly one of merge or version')
    if merge_id is not None:
        row = db.execute('SELECT * FROM merge_event WHERE merge=?',
                         (journal.identifier(merge_id, 'merge'),)).fetchone()
    else:
        number = journal.integer(version, 1, journal.MAX_SEQUENCE, 'version')
        row = db.execute('SELECT * FROM merge_event WHERE version=?', (number,)).fetchone()
    if row is None:
        raise ServiceError(404, 'merge_unknown', 'Merge decision does not exist')
    packets = [item['packet'] for item in db.execute(
        'SELECT packet FROM merge_source WHERE merge=? ORDER BY position', (row['merge'],))]
    decisions = db.execute(
        'SELECT record,adopted,shelved FROM merge_decision WHERE merge=? ORDER BY record',
        (row['merge'],)).fetchall()
    return {'merge': row['merge'], 'version': row['version'], 'digest': row['digest'],
            'packets': packets,
            'adopted': [{'record': item['record'], 'packet': item['adopted']} for item in decisions],
            'shelved': [{'record': item['record'], 'packet': item['shelved']} for item in decisions],
            'reason': row['reason'], 'created_at': row['created_at']}
