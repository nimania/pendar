"""Read-only inventory and lossless SQLite recovery candidate; never promote automatically."""
import argparse
import hashlib
import json
import pathlib
import shutil
import sqlite3
import struct
import time

def qi(s):
    return '"' + s.replace('"','""') + '"'

def ro(path):
    return sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)

def schema(con):
    return tuple(con.execute("select type,name,tbl_name,sql from sqlite_schema where name not like 'sqlite_%' order by type,name"))

def fingerprint(con):
    # Order-independent fingerprints with multiplicity; full table scans avoid reading damaged secondary indexes.
    out = {}
    for typ, name, _, sql in schema(con):
        if typ != 'table' or not sql or sql.upper().startswith('CREATE VIRTUAL TABLE'):
            continue
        count, total, xor = 0, 0, 0
        for row in con.execute('select * from '+qi(name)+' NOT INDEXED'):
            digest = hashlib.sha256()
            for v in row:
                if v is None: b = b'N'
                elif isinstance(v, bytes): b = b'B'+v
                elif isinstance(v, str): b = b'S'+v.encode('utf-8')
                elif isinstance(v, int): b = b'I'+str(v).encode('ascii')
                elif isinstance(v, float): b = b'F'+struct.pack('!d',v)
                else: raise TypeError(type(v))
                digest.update(len(b).to_bytes(8,'big')); digest.update(b)
            d = int.from_bytes(digest.digest(),'big')
            count+=1; total=(total+d)%(2**256); xor^=d
        out[name]=(count,total,xor)
    return out

def report(check, **kwargs):
    print(json.dumps({'check':check, **kwargs},sort_keys=True),flush=True)

def check(con):
    return tuple(x[0] for x in con.execute('pragma integrity_check'))

def published(con):
    return con.execute("select count(*) from stories NOT INDEXED where status = 'published'").fetchone()[0]

def candidate(path):
    path = pathlib.Path(path)
    if not path.is_file() or path.stat().st_size == 0:
        report('missing_archive'); return 2
    report('source',size=path.stat().st_size,sha256=hashlib.file_digest(path.open('rb'),'sha256').hexdigest())
    # No automatic fallback to a new empty database, and no edits to the restored source.
    try:
        with ro(path) as con:
            initial=check(con)
            report('source_integrity',ok=initial==('ok',),errors=len(initial) if initial!=('ok',) else 0)
    except sqlite3.Error as exc:
        report('source_integrity',ok=False,error_type=type(exc).__name__)
        initial=()
    try:
        with ro(path) as con:
            oldschema=schema(con)
            old=fingerprint(con)
            oldcount=published(con)
        report('source_tables',tables=len(old),published_stories=oldcount)
    except (sqlite3.Error,OSError,UnicodeError) as exc:
        report('source_tables_unreadable',error_type=type(exc).__name__); return 3
    if oldcount<10000:
        report('historical_archive_below_minimum',published_stories=oldcount); return 4
    if initial==('ok',):
        report('source_healthy',published_stories=oldcount); return 0
    dst=path.with_name('build.reindex-candidate.db')
    if dst.exists():
        report('candidate_already_exists'); return 5
    shutil.copyfile(path,dst)
    try:
        with sqlite3.connect(dst) as con:
            con.execute('REINDEX')
            con.commit()
        with ro(dst) as con:
            integrity=check(con)
            new_schema=schema(con)
            new=fingerprint(con)
            newcount=published(con)
            fk_errors=sum(1 for _ in con.execute('PRAGMA foreign_key_check'))
        exact=(old==new and oldschema==new_schema and oldcount==newcount)
        report('candidate_validation',integrity_ok=integrity==('ok',),schema_and_table_fingerprints_match=exact,published_stories=newcount,foreign_key_errors=fk_errors)
        if integrity==('ok',) and exact and fk_errors==0:
            report('lossless_candidate_verified',published_stories=newcount)
            return 0
        return 6
    except (sqlite3.Error,OSError,UnicodeError) as exc:
        report('candidate_reindex_failed',error_type=type(exc).__name__); return 7

def self_test():
    with sqlite3.connect(':memory:') as con:
        con.execute('create table stories(id integer primary key, status text, value blob)')
        con.execute('create index status_idx on stories(status)')
        con.executemany('insert into stories values (?,?,?)', [(1,'published',b'x'),(2,'draft',b'y')])
        old=fingerprint(con)
        assert published(con)==1
        con.execute('REINDEX')
        assert fingerprint(con)==old and check(con)==('ok',)
        con.execute('update stories set value=? where id=1',(b'z',))
        assert fingerprint(con)!=old
    print('self-test passed')
if __name__=='__main__':
    p=argparse.ArgumentParser()
    p.add_argument('--self-test',action='store_true')
    p.add_argument('--path',default='backend/build.db')
    args=p.parse_args()
    if args.self_test: self_test()
    else: raise SystemExit(candidate(args.path))
