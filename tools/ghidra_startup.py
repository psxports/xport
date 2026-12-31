import hashlib, json, sqlite3
from pathlib import Path


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def validate(root, config):
    root = Path(root).resolve()
    if config.get('analysis', {}).get('evidence_backend') != 'ghidra':
        raise ValueError('Ghidra backend is not selected')
    index = (root / config['paths']['analysis_database']).resolve()
    run = (root / config.get('analysis', {}).get('ghidra_sdk_run', 'status/psyq-analyzer/ghidra-only-v1')).resolve()
    if not run.is_relative_to((root / 'status').resolve()):
        raise ValueError('Ghidra SDK evidence must be inside project status')
    summary = json.loads((run/'summary.json').read_text(encoding='utf-8-sig'))
    verification = json.loads((run/'verification.json').read_text(encoding='utf-8-sig'))
    if not verification.get('passed') or digest(index) != summary.get('input_index_sha256') or digest(index) != verification.get('input_index_sha256'):
        raise ValueError('Ghidra SDK input index changed')
    sdk = sqlite3.connect((run/'candidates.sqlite').as_uri()+'?mode=ro',uri=True)
    db = sqlite3.connect(index.as_uri()+'?mode=ro',uri=True)
    try:
        if db.execute('PRAGMA integrity_check').fetchone()[0]!='ok' or db.execute('PRAGMA foreign_key_check').fetchall() or sdk.execute('PRAGMA integrity_check').fetchone()[0]!='ok':
            raise ValueError('Ghidra index integrity failed')
        metadata=dict(sdk.execute('SELECT key,value FROM metadata'))
        if metadata.get('source_index_sha256')!=digest(index) or metadata.get('verification_sha256')!=digest(run/'verification.json') or metadata.get('catalog_sha256')!=summary.get('catalog_sha256'):
            raise ValueError('SDK candidate catalog provenance changed')
        if summary.get('accepted')!=0 or sdk.execute("SELECT count(*) FROM candidates WHERE status!='pending_review'").fetchone()[0]:
            raise ValueError('Unexpected accepted SDK identity')
        for image,address,listing,pseudocode,mips_hash,pseudocode_hash in db.execute('SELECT f.image,f.address,f.listing,f.pseudocode,h.mips_sha256,h.pseudocode_sha256 FROM functions f JOIN ghidra_content_hashes h ON h.image=f.image AND h.address=f.address'):
            listing_path=(root/listing).resolve()
            if not listing_path.is_relative_to(root/'status/ghidra') or digest(listing_path)!=mips_hash:
                raise ValueError('Canonical MIPS content changed')
            if pseudocode:
                pseudo_path=(root/pseudocode).resolve()
                if not pseudo_path.is_relative_to(root/'orig/images') or digest(pseudo_path)!=pseudocode_hash:
                    raise ValueError('Ghidra pseudocode content changed')
            elif pseudocode_hash is not None:
                raise ValueError('Unexpected pseudocode hash')
        if db.execute('SELECT count(*) FROM functions').fetchone()[0]!=db.execute('SELECT count(*) FROM ghidra_content_hashes').fetchone()[0]:
            raise ValueError('Ghidra content identity inventory differs')
        candidates=sdk.execute('SELECT image,address,original_sha256 FROM candidates').fetchall()
        if len(candidates)!=summary.get('candidates'):
            raise ValueError('SDK candidate count differs')
        for image,address,sha in candidates:
            row=db.execute('SELECT sha256 FROM functions WHERE image=? AND address=?',(image,address)).fetchone()
            if not row or row[0]!=sha: raise ValueError('SDK candidate body identity differs')
        counts={}
        for image in config.get('analysis',{}).get('images',[]):
            folder=(root/config['paths']['ghidra_exports']/image).resolve()
            if not folder.is_relative_to(root/'orig/images'): raise ValueError('Invalid Ghidra export path')
            receipt=json.loads((folder/'verification.json').read_text(encoding='utf-8-sig'))
            raw=(root/'bin/DATA'/image).read_bytes()
            if hashlib.sha256(raw).hexdigest()!=receipt['source_sha256']: raise ValueError('Original image changed')
            index_image=db.execute('SELECT base,file_offset,gp,sha256 FROM images WHERE id=?',(image,)).fetchone()
            if not index_image or index_image[2]!=int(receipt['gp'],16) or index_image[3]!=receipt['source_sha256']: raise ValueError('Ghidra image/GP identity differs')
            base,offset,gp,_=index_image
            seed=json.loads((folder/'seed-input.json').read_text(encoding='utf-8-sig'))
            if int(seed['gp'],16)!=gp or int(seed['load']['base'],16)!=base or seed['load']['offset']!=offset:
                raise ValueError('Ghidra load or GP seed differs')
            if raw[:8]==b'PS-X EXE':
                import startup
                initializers=startup.runtime_gp_initializers(raw[offset:],base)
                values={row['value'] for row in initializers}
                if values!={gp}: raise ValueError('Original executable GP initializer is ambiguous or differs')
            else:
                relative=config.get('analysis',{}).get('ghidra_gp_observations',{}).get(image)
                if not relative: raise ValueError('Overlay GP observation missing')
                observation=(root/relative).resolve()
                if not observation.is_relative_to(root/'status') or digest(observation)!=seed.get('gp_observation_sha256'):
                    raise ValueError('Overlay GP observation changed')
                observed=json.loads(observation.read_text(encoding='utf-8-sig'))
                pc=int(observed['pc'],16); data=bytes.fromhex(observed['snapshot_hex'])
                if not observed.get('match') or int(observed['gp'],16)!=gp or not data or pc<base or raw[pc-base:pc-base+len(data)]!=data:
                    raise ValueError('Overlay observation GP or bytes differ')
            for item in receipt['files']:
                path=(folder/item['path']).resolve()
                if not path.is_relative_to(folder) or digest(path)!=item['sha256']: raise ValueError('Ghidra artifact changed')
            report=json.loads((folder/'export-report.json').read_text(encoding='utf-8-sig'))
            if report.get('image')!=image or len(report['functions'])!=receipt['functions']: raise ValueError('Ghidra inventory differs')
            payload=raw[offset:]
            for row in report['functions']:
                if int(row['actual_gp'],16)!=gp: raise ValueError('Ghidra function GP differs')
                body=bytearray()
                for start,end in row['chunks']:
                    if not base<=start<end<=base+len(payload): raise ValueError('Ghidra body escapes original')
                    body.extend(payload[start-base:end-base])
                if hashlib.sha256(body).hexdigest()!=row['ghidra_body_sha256']: raise ValueError('Ghidra body differs from original')
            report_path=run/(image+'.json')
            if digest(report_path)!=summary['files'].get(report_path.name): raise ValueError('SDK report changed')
            sdk_report=json.loads(report_path.read_text(encoding='utf-8-sig'))
            if sdk_report['input_sha256']!=receipt['source_sha256'] or sdk_report['gp']!=gp: raise ValueError('SDK scan image/GP differs')
            report_rows={row['address']:row for row in sdk_report['ghidra_candidates']}
            database_rows=sdk.execute('SELECT address,original_sha256,status,strong_covering,symbol_status,sdk_names,signature_ids FROM candidates WHERE image=?',(image,)).fetchall()
            if len(report_rows)!=len(sdk_report['ghidra_candidates']) or len(report_rows)!=len(database_rows): raise ValueError('SDK candidate report inventory differs')
            for address,sha,status,strong,symbol_status,names,signatures in database_rows:
                row=report_rows.get(address)
                if not row or row['original_sha256']!=sha or row['status']!=status or row['strong_covering']!=strong or row.get('symbol_status')!=symbol_status or row['sdk_names']!=json.loads(names) or row['signature_ids']!=json.loads(signatures):
                    raise ValueError('SDK candidate report differs from catalog')
            counts[image]=len(database_rows)
        if sum(counts.values())!=len(candidates): raise ValueError('SDK candidates include unknown images')
        roots=config.get('analysis',{}).get('native_entrypoints',[])
        if not roots: raise ValueError('Explicit Ghidra native entrypoints required')
        for row in roots:
            address=int(str(row['address']),0)
            if not db.execute('SELECT 1 FROM functions WHERE image=? AND address=?',(row['image'],address)).fetchone(): raise ValueError('Ghidra native entrypoint missing')
        return {'backend':'ghidra','analysis_database':str(index.relative_to(root)),'analysis_sha256':digest(index),'sdk_candidates':str((run/'candidates.sqlite').relative_to(root)),'sdk_candidates_sha256':digest(run/'candidates.sqlite'),'pending_by_image':counts,'accepted':0,'pending':len(candidates),'limitations':['Ghidra boundaries and pseudocode are unreviewed','SDK matches are candidates pending boundary and ABI review','Cross-image calls, data references and similarity are incomplete']}
    finally:
        sdk.close(); db.close()
