import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
import hashlib

_project = tempfile.TemporaryDirectory()
_root = Path(_project.name)
(_root/'xport-project.json').write_text(json.dumps({
    'schema': 1,
    'name': 'Similarity test',
    'paths': {'similarity_directory': 'status/similarity'},
}))
os.environ['XPORT_PROJECT'] = str(_root)
import function_similarity
os.environ.pop('XPORT_PROJECT')


class FunctionSimilarityTests(unittest.TestCase):
    def test_zero_filled_reservation_is_not_a_reuse_candidate(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.executescript('''
        CREATE TABLE images(id TEXT,source TEXT,sha256 TEXT,base INTEGER,file_offset INTEGER);
        CREATE TABLE functions(image TEXT,address INTEGER,name TEXT,bytes INTEGER,sha256 TEXT,status TEXT,boundary_status TEXT);
        CREATE TABLE chunks(image TEXT,function INTEGER,start INTEGER,end INTEGER);
        CREATE TABLE instructions(image TEXT,function INTEGER,address INTEGER,word TEXT,disassembly TEXT);
        ''')
        raw = bytes(8)
        (_root / 'zero.bin').write_bytes(raw)
        sha = hashlib.sha256(raw).hexdigest()
        db.execute('INSERT INTO images VALUES(?,?,?,?,?)', ('MAIN', 'zero.bin', sha, 0x80010000, 0))
        db.execute('INSERT INTO functions VALUES(?,?,?,?,?,?,?)',
                   ('MAIN', 0x80010000, 'reservation', 8, sha, 'TODO', 'rejected_zero_filled_overlay_reservation'))
        self.assertEqual(function_similarity.load_functions(db), [])

    def test_instruction_rows_preserve_ida_chunk_order(self):
        db = sqlite3.connect(':memory:')
        db.executescript('''
        CREATE TABLE chunks(image TEXT,function INTEGER,start INTEGER,end INTEGER);
        CREATE TABLE instructions(image TEXT,function INTEGER,address INTEGER,word TEXT,disassembly TEXT);
        ''')
        image, function = 'GAME.EXE', 0x80002000
        db.executemany('INSERT INTO chunks VALUES(?,?,?,?)', [
            (image, function, 0x80002000, 0x80002008),
            (image, function, 0x80001000, 0x80001008),
        ])
        db.executemany('INSERT INTO instructions VALUES(?,?,?,?,?)', [
            (image, function, 0x80001004, '00000004', 'tail 2'),
            (image, function, 0x80002004, '00000002', 'entry 2'),
            (image, function, 0x80001000, '00000003', 'tail 1'),
            (image, function, 0x80002000, '00000001', 'entry 1'),
        ])

        rows = function_similarity.function_instruction_rows(db, image, function)

        self.assertEqual([row[0] for row in rows], [0x80002000, 0x80002004, 0x80001000, 0x80001004])


if __name__ == '__main__':
    unittest.main()
