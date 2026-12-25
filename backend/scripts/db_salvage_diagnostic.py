"""One-off SQLite salvage diagnostics. No publish, external API, or cache writes."""
import hashlib
import json
import pathlib
import shutil
import sqlite3
import subprocess
import tempfile

def report(check, **kwargs):
    print(json.dumps({'check':check, **kwargs},sort_keys=True),flush=True)

def ro(path):
    return sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True)

def qs(name):
    return '"'+name.replace('"','""')+'"'

def inventory(path):
    result={}
    unreadable=[]
    with ro(path) as con:
        try:
            integrity=con.execute('pragma integrity_check').fetchall()==[('ok',)]
        except sqlite3.Error:
            integrity=False
        for (name,) in con.execute("select name from sqlite_schema where type='table' and name not like 'sqlite_%'"):
            try:
                # NOT INDEXED avoids amplifying broken secondary indexes.
                result[name]=con.execute('select count(*) from '+qs(name)+' NOT INDEXED').fetchone()[0]
            except sqlite3.Error:
                unreadable.append(name)
        try:
            p=con.execute("select count(*) from stories NOT INDEXED where status='published'").fetchone()[0]
        except sqlite3.Error:
            p=None
        try:
            fk_errors=sum(1 for _ in con.execute('pragma foreign_key_check'))
        except sqlite3.Error:
            fk_errors=None
    return {'integrity_ok':integrity,'counts':result,'unreadable':unreadable,'published_stories':p,'foreign_key_errors':fk_errors}

def describe(label, value, source=None):
    data={'integrity_ok':value['integrity_ok'],'readable_tables':len(value['counts']),
          'unreadable_tables':len(value['unreadable']),'published_stories':value['published_stories'],
          'foreign_key_errors':value['foreign_key_errors']}
    if source:
        counts=source['counts']
        data.update(readable_table_counts_matching=sum(value['counts'].get(k)==v for k,v in counts.items()),
                    compared_tables=len(counts),
                    lost_and_found_rows=value['counts'].get('lost_and_found',0))
    report(label,**data)

original=pathlib.Path('backend/build.db')
if not original.is_file():
    report('source_missing'); raise SystemExit(2)
with original.open('rb') as f:
    original_sha=hashlib.file_digest(f,'sha256').hexdigest()
report('source_reference',size=original.stat().st_size,sha256=original_sha)
try:
    before=inventory(original)
    describe('source',before)
except sqlite3.Error:
    before=None
    report('source_schema_unreadable')
with tempfile.TemporaryDirectory(prefix='pendar-repair-') as name:
    work=pathlib.Path(name)
    if shutil.disk_usage(work).free < original.stat().st_size*4:
        report('not_enough_scratch_for_safe_copy'); raise SystemExit(3)
    copy=work/'reindex.db'
    shutil.copyfile(original,copy)
    try:
        with sqlite3.connect(copy) as con:
            con.execute('REINDEX')
            con.commit()
        repaired=inventory(copy)
        describe('reindex_candidate',repaired,before)
        if repaired['integrity_ok'] and repaired['published_stories'] is not None and repaired['published_stories']>=10000:
            report('reindex_candidate_readable_not_promoted',reason='Source comparison incomplete; manual review required')
    except sqlite3.Error as exc:
        report('reindex_error',error_type=type(exc).__name__)
    # .recover runs on a separate unchanged work copy, never the active file.
    corrupt=work/'source.db'
    shutil.copyfile(original,corrupt)
    sqlite=shutil.which('sqlite3')
    if not sqlite:
        report('sqlite_cli_unavailable'); raise SystemExit(4)
    dump=work/'recovered.sql'
    diagnostics=work/'recover.stderr'
    with dump.open('wb') as stdout, diagnostics.open('wb') as stderr:
        code=subprocess.run([sqlite,'-readonly',str(corrupt),'.recover --ignore-freelist'],stdout=stdout,stderr=stderr).returncode
    report('recover_sql',exit_code=code,bytes=dump.stat().st_size,diagnostic_bytes=diagnostics.stat().st_size)
    if code or dump.stat().st_size==0:
        report('recovery_incomplete_not_promoted')
        raise SystemExit(5)
    recovered=work/'salvaged.db'
    playback=work/'restore.stderr'
    with dump.open('rb') as stdin, playback.open('wb') as stderr:
        restore=subprocess.run([sqlite,'-bail',str(recovered)],stdin=stdin,stdout=subprocess.DEVNULL,stderr=stderr).returncode
    report('recover_replay',exit_code=restore,diagnostic_bytes=playback.stat().st_size)
    if recovered.is_file():
        try:
            salvaged=inventory(recovered)
            describe('salvage_candidate',salvaged,before)
        except sqlite3.Error as exc:
            report('salvage_candidate_unreadable',error_type=type(exc).__name__)
    with original.open('rb') as f:
        assert hashlib.file_digest(f,'sha256').hexdigest()==original_sha,'Original changed; unsafe'
    report('source_unchanged',verified=True)
    # A recovered file cannot automatically replace original if source fingerprints were unavailable.
    report('no_promotion', reason='No verified lossless baseline; raw database not uploaded from public run')
