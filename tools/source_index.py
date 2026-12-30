"""Index C implementations and declarations without requiring one function per file"""
from collections import Counter, defaultdict
from copy import deepcopy
from contextlib import closing
from functools import lru_cache
from pathlib import Path
import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import time

PARSER_VERSION='c-cpp-source-index-v14'
CODE_EXTENSIONS=('.c','.cpp')
HEADER_EXTENSIONS=('.h','.hpp')
SOURCE_EXTENSIONS=CODE_EXTENSIONS+HEADER_EXTENSIONS
IDENT=re.compile(r'\b[A-Za-z_]\w*\b')
CONTROL={'if','for','while','switch','sizeof','return'}
KEYWORDS={'auto','break','case','char','const','continue','default','do','double','else','enum','extern','float','for','goto','if','inline','int','long','register','restrict','return','short','signed','sizeof','static','struct','switch','typedef','union','unsigned','void','volatile','while','_Bool','_Atomic','_Complex'}


def sha(data):return hashlib.sha256(data).hexdigest()


def replace_database(source,temporary):
    if os.name!='nt':return temporary.replace(source)
    import ctypes
    kernel32=ctypes.WinDLL('kernel32',use_last_error=True)
    if not kernel32.ReplaceFileW(str(source),str(temporary),None,1,None,None):
        raise ctypes.WinError(ctypes.get_last_error())


def source_relative(root,path):
    return Path(os.path.relpath(path.resolve(),root.resolve())).as_posix()


def source_inventory(root):
    shared=Path(__file__).resolve().parents[1]/'src'
    roots=[root/'src']
    if shared.resolve()!=(root/'src').resolve():roots.append(shared)
    paths={path.resolve() for source_root in roots for path in source_root.rglob('*') if path.is_file() and path.suffix.lower() in SOURCE_EXTENSIONS}
    return sorted(paths,key=lambda path:source_relative(root,path))


def mask_c(text, *, directives=True):
    """Preserve offsets/newlines while hiding comments, literals and directives"""
    out=list(text);i=0;state='code'
    while i<len(text):
        c=text[i];n=text[i+1] if i+1<len(text) else ''
        if state=='code':
            if c=='/' and n=='/':out[i]=out[i+1]=' ';i+=2;state='line';continue
            if c=='/' and n=='*':out[i]=out[i+1]=' ';i+=2;state='block';continue
            if c=='"':out[i]=' ';i+=1;state='string';continue
            if c=="'":out[i]=' ';i+=1;state='char';continue
        elif state=='line':
            if c=='\n':state='code'
            else:out[i]=' '
        elif state=='block':
            if c=='*' and n=='/':out[i]=out[i+1]=' ';i+=2;state='code';continue
            if c!='\n':out[i]=' '
        else:
            if c=='\\' and n:out[i]=' ';out[i+1]=' ' if n!='\n' else '\n';i+=2;continue
            if (state=='string' and c=='"') or (state=='char' and c=="'"):out[i]=' ';state='code'
            elif c!='\n':out[i]=' '
        i+=1
    # Preprocessor directives are not C declarations; blank continuations too
    lines=''.join(out).splitlines(True);offset=0;continued=False
    for line in lines:
        directive=directives and (continued or line.lstrip().startswith('#'))
        continued=directive and line.rstrip('\r\n').rstrip().endswith('\\')
        if directive:
            for j,ch in enumerate(line):
                if ch not in '\r\n':out[offset+j]=' '
        offset+=len(line)
    masked=''.join(out)
    # Linkage blocks are transparent to free-function and declaration indexing
    for match in re.finditer(r'\bextern\s+"C"\s*\{',text):
        if masked[match.start():match.start()+6]!='extern':continue
        opening=match.end()-1
        closing=matching(masked,opening)
        if closing is None:continue
        for offset in range(match.start(),match.end()):
            if out[offset]!='\n':out[offset]=' '
        out[closing]=' '
    return ''.join(out)


def matching(text,start,opening='{',closing='}'):
    depth=0
    for i in range(start,len(text)):
        if text[i]==opening:depth+=1
        elif text[i]==closing:
            depth-=1
            if depth==0:return i
    raise ValueError('Unclosed '+opening+' at offset '+str(start))


def backward_paren(text,close):
    depth=0
    for i in range(close,-1,-1):
        if text[i]==')':depth+=1
        elif text[i]=='(':
            depth-=1
            if depth==0:return i
    return None


def line_number(text,offset):return text.count('\n',0,offset)+1


def _parse_functions(text,path):
    masked=mask_c(text);result=[];statement=0;i=0;depth=0
    while i<len(masked):
        c=masked[i]
        if c=='{' and depth==0:
            prefix=masked[statement:i];trim=len(prefix.rstrip())
            close_paren=statement+trim-1
            open_paren=backward_paren(masked,close_paren) if trim and masked[close_paren]==')' else None
            name_match=re.search(r'([A-Za-z_]\w*)\s*$',masked[statement:open_paren] if open_paren is not None else '')
            is_function=bool(name_match and name_match.group(1) not in CONTROL and '=' not in masked[statement:open_paren])
            # Qualified out-of-class methods include constructors with initializer lists
            qualified=list(re.finditer(r'((?:[A-Za-z_]\w*::)+~?[A-Za-z_]\w*)\s*\(',prefix))
            qualified_name=None
            for candidate in qualified:
                opening=statement+candidate.end()-1
                closing=matching(masked,opening,'(',')')
                suffix=masked[closing+1:i].strip()
                if not suffix or suffix in ('const','noexcept','const noexcept') or suffix.startswith(':'):
                    qualified_name=candidate.group(1)
                    break
            if qualified_name:
                is_function=True
            end=matching(masked,i)
            if is_function:
                start=statement
                while start<i and masked[start].isspace():start+=1
                name=qualified_name or name_match.group(1);body=text[start:end+1]
                markers=[(int(a,16),image) for a,image in re.findall(r'\b(?:FF_)?FUNCTION_MARKER(?:_ARGS)?\b\s*\(\s*0x([0-9A-Fa-f]{8})u?\s*,\s*"([^"]+)"',body)]
                prefix=text[max(0,start-512):start]
                original_match=re.search(r'/\*\s*Original:\s*(?:([A-Za-z0-9_.-]+):)?([A-Za-z_]\w*?_([0-9A-Fa-f]{8}))\.\s*\*/\s*$',prefix,re.S)
                originals=[(original_match.group(2),int(original_match.group(3),16))] if original_match else []
                if original_match and original_match.group(1):
                    identity=(int(original_match.group(3),16),original_match.group(1))
                    if identity not in markers:markers.append(identity)
                result.append(dict(path=path,name=name,start=start,end=end+1,
                    start_line=line_number(text,start),end_line=line_number(text,end),
                    sha256=sha(body.encode()),identifiers=sorted(set(IDENT.findall(mask_c(body)))),markers=markers,originals=originals))
                i=end+1;statement=i;continue
            depth=1;i+=1;continue
        if c=='{' :depth+=1
        elif c=='}':
            depth=max(0,depth-1)
        elif c==';' and depth==0:statement=i+1
        i+=1
    return result


@lru_cache(maxsize=16)
def _cached_functions(text,path):
    return _parse_functions(text,path)


def functions(text,path):
    """return independent rows while reusing identical source text and paths"""
    return deepcopy(_cached_functions(text,path))


def header_functions(text,path):
    """Index ordinary inline definitions in named C++ scopes, preserving source ranges"""
    result=[]

    def visit(start,end,scope):
        fragment=text[start:end];masked=mask_c(fragment);parse=list(fragment)
        # access labels and member cv qualifiers are not part of the return type
        for match in re.finditer(r'\b(?:public|protected|private)\s*:',masked):
            for offset in range(match.start(),match.end()):
                if parse[offset] not in '\r\n':parse[offset]=' '
        for match in re.finditer(r'(?<=\))\s*(?:(?:const|volatile|noexcept)\s*)+(?=\{)',masked):
            for offset in range(match.start(),match.end()):
                if parse[offset] not in '\r\n':parse[offset]=' '
        statement=0;i=0;children=[]
        while i<len(masked):
            if masked[i]=='{':
                closing=matching(masked,i)
                prefix=re.sub(r'\b(?:public|protected|private)\s*:', '', masked[statement:i]).strip()
                named=re.fullmatch(r'(?:class|struct|union|namespace)\s+([A-Za-z_]\w*)(?:\s*:[^{};]*)?',prefix)
                if named:
                    children.append((start+i+1,start+closing,scope+[named.group(1)]))
                    for offset in range(statement,closing+1):
                        if parse[offset] not in '\r\n':parse[offset]=' '
                i=closing+1;statement=i;continue
            if masked[i]==';':statement=i+1
            i+=1
        for item in functions(''.join(parse),path):
            # constructor initializer lists need a richer declarator parser
            opening=masked.find('{',item['start'],item['end'])
            prefix=masked[item['start']:opening]
            if re.search(r'(?<!:):(?!:)',prefix):continue
            local_start=item['start'];local_end=item['end']
            item['start']=start+local_start;item['end']=start+local_end
            body=text[item['start']:item['end']]
            item['sha256']=sha(body.encode())
            item['start_line']=line_number(text,item['start'])
            item['end_line']=line_number(text,item['end']-1)
            item['identifiers']=sorted(set(IDENT.findall(mask_c(body))))
            if scope and '::' not in item['name']:
                name=item['name']
                if re.search(r'~\s*'+re.escape(name)+r'\s*\(',prefix):name='~'+name
                item['name']='::'.join(scope+[name])
            result.append(item)
        for child in children:visit(*child)

    visit(0,len(text),[])
    return sorted(result,key=lambda item:item['start'])


def statement_macro_functions(text,path):
    """index complete marked caller-side operations without inventing C frames"""
    pattern=r'(?m)^[ \t]*#[ \t]*define[ \t]+(sub_[0-9A-Fa-f]{8})\(([^)\r\n]*)\)'
    if not re.search(pattern,text):return []
    visible=mask_c(text,directives=False);result=[]
    for head in re.finditer(pattern,visible):
        parameters=head.group(2).strip()
        if parameters and not re.fullmatch(r'[A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)*',parameters):continue
        end=head.start()
        for line in text[head.start():].splitlines(True):
            end+=len(line)
            if not line.rstrip('\r\n').endswith('\\'):break
        physical=text[head.start():end]
        logical=re.sub(r'\\\r?\n','',text[head.end():end])
        masked=mask_c(logical,directives=False)
        opening=re.match(r'\s*do\s*\{',masked)
        if not opening or '#' in masked:continue
        try:closing=matching(masked,opening.end()-1)
        except ValueError:continue
        if not re.fullmatch(r'\s*while\s*\(\s*0\s*\)\s*;?\s*',masked[closing+1:]):continue
        markers=[]
        for marker in re.finditer(r'\bFUNCTION_MARKER\s*\(\s*0x([0-9A-Fa-f]{8})u?\s*,\s*"([^"\r\n]+)"',logical):
            if masked[marker.start():marker.start()+15]!='FUNCTION_MARKER':continue
            markers.append((int(marker.group(1),16),marker.group(2)))
        if len(markers)!=1 or markers[0][0]!=int(head.group(1)[4:],16):continue
        result.append(dict(path=path,name=head.group(1),kind='statement_macro',
            start=head.start(),end=end,start_line=line_number(text,head.start()),
            end_line=line_number(text,end-1),sha256=sha(physical.encode()),
            identifiers=sorted(set(IDENT.findall(masked))|{head.group(1)}),
            markers=markers,originals=[]))
    return result


def source_functions(text,path):
    if Path(path).suffix.lower() not in HEADER_EXTENSIONS:return functions(text,path)
    return sorted(header_functions(text,path)+statement_macro_functions(text,path),key=lambda item:item['start'])


def declaration_names(snippet,kind_hint=None):
    clean=mask_c(snippet).strip();names=[];kind=kind_hint
    if snippet.lstrip().startswith('#define'):
        m=re.match(r'\s*#define\s+([A-Za-z_]\w*)',snippet);return ([m.group(1)] if m else []),'macro'
    tokens=IDENT.findall(clean)
    if not tokens:return [],kind or 'declaration'
    if re.search(r'\btypedef\b',clean):
        pointer=re.search(r'\(\s*\*\s*([A-Za-z_]\w*)\s*\)',clean)
        return [pointer.group(1) if pointer else tokens[-1]],'type'
    paren=clean.find('(')
    if paren>=0 and '=' not in clean[:paren]:
        m=re.search(r'([A-Za-z_]\w*)\s*$',clean[:paren])
        if m and m.group(1) not in CONTROL:return [m.group(1)],'prototype'
    if re.search(r'\b(?:extern|static)\b',clean) or '[' in clean or '=' in clean:
        for part in clean.rstrip(';').split(','):
            before=re.split(r'[=\[]',part,1)[0];ids=[x for x in IDENT.findall(before) if x not in KEYWORDS]
            if ids:names.append(ids[-1])
        return sorted(set(names)),kind or 'object'
    return [],kind or 'declaration'


def declarations(text,path,is_header):
    result=[]
    # Macros are line-based and may continue
    lines=text.splitlines(True);offset=0;i=0
    while i<len(lines):
        line=lines[i];start=offset
        if line.lstrip().startswith('#define'):
            snippet=line;offset+=len(line)
            while snippet.rstrip('\r\n').rstrip().endswith('\\') and i+1<len(lines):
                i+=1;snippet+=lines[i];offset+=len(lines[i])
            names,kind=declaration_names(snippet,'macro')
            for name in names:result.append(dict(path=path,name=name,kind=kind,start=start,end=start+len(snippet),start_line=line_number(text,start),end_line=line_number(text,start+len(snippet)),sha256=sha(snippet.encode())))
        else:offset+=len(line)
        i+=1
    masked=mask_c(text);body_ranges=[(f['start'],f['end']) for f in functions(text,path)] if not is_header else []
    for a,b in body_ranges:masked=masked[:a]+' '*(b-a)+masked[b:]
    start=0;depth=0
    for i,c in enumerate(masked):
        if c=='{':depth+=1
        elif c=='}':depth=max(0,depth-1)
        elif c==';' and depth==0:
            begin=start
            while begin<i and masked[begin].isspace():begin+=1
            snippet=text[begin:i+1];names,kind=declaration_names(masked[begin:i+1])
            for name in names:
                result.append(dict(path=path,name=name,kind=kind,start=begin,end=i+1,
                    start_line=line_number(text,begin),end_line=line_number(text,i),sha256=sha(snippet.encode())))
            start=i+1
    unique={}
    for item in result:unique[(item['path'],item['name'],item['start'],item['end'])]=item
    return list(unique.values())


def relative_source(root,path):
    resolved=(root/path).resolve()
    if not resolved.is_relative_to((root/'src').resolve()):raise ValueError('Implementation source outside src: '+str(path))
    return resolved.relative_to(root).as_posix(),resolved


def ledger_source(root,entry):
    """Keep explicitly retired native copies separate from executable source bindings"""
    retired=entry.get('native_retirement')
    if retired is None:return relative_source(root,entry['source'])
    if not isinstance(retired,dict) or retired.get('kind') not in ('shared_sdk','native_inline','native_virtual','native_unused_interface'):
        raise ValueError('Invalid native retirement kind: '+str(entry.get('source')))
    if not retired.get('reason') or not retired.get('current_contract') or not isinstance(retired.get('evidence'),list) or not retired['evidence']:
        raise ValueError('Native retirement requires reason, current contract and evidence')
    for reference in retired['evidence']:
        if not isinstance(reference,str):raise ValueError('Invalid native retirement evidence')
        path=(root/reference.split('#',1)[0]).resolve()
        if not path.is_relative_to(root.resolve()) or not path.is_file():
            raise ValueError('Missing project native retirement evidence: '+reference)
    return None,None


def include_closure(root,relative,texts):
    todo=[relative];seen=set()
    while todo:
        current=todo.pop()
        if current in seen:continue
        seen.add(current);base=(root/current).parent
        for name in re.findall(r'^\s*#\s*include\s*"([^"]+)"',texts[current],re.M):
            options=[(base/name).resolve(),(root/'src'/name).resolve(),(Path(__file__).resolve().parents[1]/'src'/name).resolve()]
            target=next((p for p in options if p.is_file() and source_relative(root,p) in texts),None)
            if target:
                rel=source_relative(root,target)
                if rel in texts:todo.append(rel)
    return seen


def select_implementation(entry,candidates):
    address=entry['address'];image=entry['image']
    exact=[f for f in candidates if (address,image) in f['markers']];basis='marker';multiple=False
    if len(exact)>1 and entry.get('semantic_name'):
        named=[f for f in exact if f['name']==entry['semantic_name'] and f['markers']==[(address,image)]]
        if len(named)==1:return named[0],'mapped','ledger_semantic_name_and_marker'
    if not exact and entry.get('original_name'):
        exact=[f for f in candidates if (entry['original_name'],address) in f.get('originals',[])];basis='original_comment'
    if not exact and entry.get('semantic_name'):
        exact=[f for f in candidates if f['name']==entry['semantic_name']];basis='ledger_semantic_name'
    if not exact:
        exact=[f for f in candidates if re.fullmatch(r'FUN_(?:SLUS_)?'+f'{address:08X}',f['name'],re.I)];basis='exact_address_symbol'
    if not exact:
        containing=[f for f in candidates if re.search(f'{address:08X}',f['name'],re.I)]
        multiple=len(containing)>1;exact=containing if len(containing)==1 else [];basis='unique_address_symbol' if exact else ('multiple_candidates' if containing else 'no_explicit_address_identity')
    if len(exact)==1:return exact[0],'mapped',basis
    return None,('ambiguous' if multiple else 'unmapped'),basis


def mapping_summary(db):
    counts=dict(db.execute('SELECT mapping_status,count(*) FROM implementations GROUP BY mapping_status'))
    return dict(parser_version=PARSER_VERSION,
        source_files=db.execute('SELECT count(*) FROM source_files').fetchone()[0],
        declarations=db.execute('SELECT count(*) FROM source_declarations').fetchone()[0],
        mapped=counts.get('mapped',0),ambiguous=counts.get('ambiguous',0),unmapped=counts.get('unmapped',0),retired=counts.get('retired_native_copy',0))


def populate(db,root,ledger):
    """Create derived source tables. Ledger remains the editable mapping authority"""
    db.executescript('''
    CREATE TABLE source_files(path TEXT PRIMARY KEY,sha256 TEXT NOT NULL,bytes INTEGER NOT NULL,parser_version TEXT NOT NULL);
    CREATE TABLE implementations(image TEXT NOT NULL,address INTEGER NOT NULL,source_path TEXT,symbol TEXT,start_offset INTEGER,end_offset INTEGER,start_line INTEGER,end_line INTEGER,body_sha256 TEXT,mapping_status TEXT NOT NULL,mapping_basis TEXT,parser_version TEXT NOT NULL,PRIMARY KEY(image,address),FOREIGN KEY(image,address) REFERENCES functions(image,address),FOREIGN KEY(source_path) REFERENCES source_files(path));
    CREATE TABLE implementation_identifiers(image TEXT NOT NULL,address INTEGER NOT NULL,identifier TEXT NOT NULL,PRIMARY KEY(image,address,identifier),FOREIGN KEY(image,address) REFERENCES implementations(image,address));
    CREATE TABLE source_declarations(id INTEGER PRIMARY KEY,path TEXT NOT NULL,name TEXT NOT NULL,kind TEXT NOT NULL,start_offset INTEGER NOT NULL,end_offset INTEGER NOT NULL,start_line INTEGER NOT NULL,end_line INTEGER NOT NULL,sha256 TEXT NOT NULL,FOREIGN KEY(path) REFERENCES source_files(path));
    CREATE TABLE implementation_declarations(image TEXT NOT NULL,address INTEGER NOT NULL,declaration INTEGER NOT NULL,reason TEXT NOT NULL,PRIMARY KEY(image,address,declaration),FOREIGN KEY(image,address) REFERENCES implementations(image,address),FOREIGN KEY(declaration) REFERENCES source_declarations(id));
    CREATE INDEX implementation_source ON implementations(source_path,start_line);
    CREATE INDEX declaration_name ON source_declarations(name,path);
    ''')
    texts={};parsed={};decls=[];closure_cache={}
    paths=source_inventory(root)
    for source in paths:
        rel=source_relative(root,source);raw=source.read_bytes();text=raw.decode('utf-8-sig')
        texts[rel]=text;db.execute('INSERT INTO source_files VALUES(?,?,?,?)',(rel,sha(raw),len(raw),PARSER_VERSION))
        from marker_names import canonicalize
        parsed[rel]=canonicalize(root,source_functions(text,rel))
        decls.extend(declarations(text,rel,source.suffix.lower() in HEADER_EXTENSIONS))
    declaration_ids=defaultdict(list)
    for item in decls:
        cur=db.execute('INSERT INTO source_declarations(path,name,kind,start_offset,end_offset,start_line,end_line,sha256) VALUES(?,?,?,?,?,?,?,?)',
            (item['path'],item['name'],item['kind'],item['start'],item['end'],item['start_line'],item['end_line'],item['sha256']))
        declaration_ids[item['name']].append((cur.lastrowid,item['path']))
    mapped=ambiguous=unmapped=retired=0
    for entry in ledger:
        rel,_=ledger_source(root,entry);address=entry['address'];image=entry['image']
        if rel is None:
            if any((address,image) in item['markers'] for items in parsed.values() for item in items):
                raise ValueError('Native retirement conflicts with current marker: '+image+':'+hex(address))
            db.execute('INSERT INTO implementations VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',(image,address,None,None,None,None,None,None,None,'retired_native_copy','explicit_native_retirement',PARSER_VERSION))
            retired+=1
            continue
        if rel not in texts:raise ValueError('Ledger implementation source missing: '+rel)
        candidates=parsed.get(rel,[])
        item,status,basis=select_implementation(entry,candidates)
        if item:
            mapped+=1
            values=(item['name'],item['start'],item['end'],item['start_line'],item['end_line'],item['sha256'],status,basis)
        else:
            ambiguous+=status=='ambiguous';unmapped+=status=='unmapped'
            values=(None,None,None,None,None,None,status,basis)
        db.execute('INSERT INTO implementations VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',(image,address,rel,*values,PARSER_VERSION))
        if item:
            db.executemany('INSERT INTO implementation_identifiers VALUES(?,?,?)',[(image,address,name) for name in item['identifiers']])
            if rel not in closure_cache:closure_cache[rel]=include_closure(root,rel,texts)
            allowed=closure_cache[rel]
            for name in item['identifiers']:
                rows=[row for row in declaration_ids.get(name,[]) if row[1] in allowed]
                db.executemany('INSERT OR IGNORE INTO implementation_declarations VALUES(?,?,?,?)',[(image,address,row[0],'lexical_identifier_in_include_closure') for row in rows])
    # Discover saved drafts without changing ledger status or admitting evidence
    bound={(entry['image'],entry['address']) for entry in ledger}
    originals=list(db.execute('SELECT image,address,name FROM functions'))
    address_counts=Counter(row[1] for row in originals)
    bodies=[item for items in parsed.values() for item in items]
    for image,address,name in originals:
        if (image,address) in bound or address_counts[address]!=1:
            continue
        if not re.fullmatch(r'(?:sub_|FUN_)(?:SLUS_)?'+f'{address:08X}',name,re.I):
            continue
        candidates=[item for item in bodies if item['name']==name]
        if len(candidates)!=1:
            continue
        item=candidates[0];rel=item['path']
        if any(marker!=(address,image) for marker in item['markers']):
            continue
        db.execute('INSERT INTO implementations VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
            (image,address,rel,item['name'],item['start'],item['end'],item['start_line'],item['end_line'],item['sha256'],'mapped','unique_original_address_symbol',PARSER_VERSION))
        db.executemany('INSERT INTO implementation_identifiers VALUES(?,?,?)',[(image,address,token) for token in item['identifiers']])
        if rel not in closure_cache:closure_cache[rel]=include_closure(root,rel,texts)
        allowed=closure_cache[rel]
        for token in item['identifiers']:
            links=[row for row in declaration_ids.get(token,[]) if row[1] in allowed]
            db.executemany('INSERT OR IGNORE INTO implementation_declarations VALUES(?,?,?,?)',[(image,address,row[0],'lexical_identifier_in_include_closure') for row in links])
        mapped+=1
    return dict(parser_version=PARSER_VERSION,source_files=len(paths),declarations=len(decls),mapped=mapped,ambiguous=ambiguous,unmapped=unmapped,retired=retired)


def incremental_source_refresh(db,root,ledger,changed):
    """Refresh changed sources and their declaration links in an existing index"""
    texts={source_relative(root,p):p.read_text(encoding='utf-8-sig') for p in source_inventory(root)}
    affected=set();changed_headers=set()
    retired={(entry['address'],entry['image']) for entry in ledger if entry.get('native_retirement') is not None}
    for relative in changed:
        path=(root/relative).resolve();raw=path.read_bytes();text=raw.decode('utf-8-sig');is_header=path.suffix.lower() in HEADER_EXTENSIONS
        from marker_names import canonicalize
        parsed=canonicalize(root,source_functions(text,relative))
        if any(identity in retired for item in parsed for identity in item['markers']):
            raise ValueError('Native retirement conflicts with current marker in '+relative)
        if is_header:changed_headers.add(relative)
        declaration_ids=[r[0] for r in db.execute('SELECT id FROM source_declarations WHERE path=?',(relative,))]
        if declaration_ids:
            marks=','.join('?'*len(declaration_ids));db.execute('DELETE FROM implementation_declarations WHERE declaration IN ('+marks+')',declaration_ids)
        db.execute('DELETE FROM source_declarations WHERE path=?',(relative,))
        db.execute('UPDATE source_files SET sha256=?,bytes=?,parser_version=? WHERE path=?',(sha(raw),len(raw),PARSER_VERSION,relative))
        for item in declarations(text,relative,is_header):
            db.execute('INSERT INTO source_declarations(path,name,kind,start_offset,end_offset,start_line,end_line,sha256) VALUES(?,?,?,?,?,?,?,?)',
                (item['path'],item['name'],item['kind'],item['start'],item['end'],item['start_line'],item['end_line'],item['sha256']))
        for entry in ledger:
            rel,_=ledger_source(root,entry)
            if rel!=relative:continue
            image,address=entry['image'],entry['address'];affected.add((image,address,relative))
            db.execute('DELETE FROM implementation_declarations WHERE image=? AND address=?',(image,address))
            db.execute('DELETE FROM implementation_identifiers WHERE image=? AND address=?',(image,address))
            item,status,basis=select_implementation(entry,parsed)
            if item:
                values=(image,address,relative,item['name'],item['start'],item['end'],item['start_line'],item['end_line'],item['sha256'],status,basis,PARSER_VERSION)
            else:
                values=(image,address,relative,None,None,None,None,None,None,status,basis,PARSER_VERSION)
            db.execute('''INSERT INTO implementations VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                          ON CONFLICT(image,address) DO UPDATE SET source_path=excluded.source_path,symbol=excluded.symbol,
                          start_offset=excluded.start_offset,end_offset=excluded.end_offset,start_line=excluded.start_line,
                          end_line=excluded.end_line,body_sha256=excluded.body_sha256,mapping_status=excluded.mapping_status,
                          mapping_basis=excluded.mapping_basis,parser_version=excluded.parser_version''',values)
            if item:db.executemany('INSERT INTO implementation_identifiers VALUES(?,?,?)',[(image,address,name) for name in item['identifiers']])
    if changed_headers:
        closure_cache={}
        for image,address,relative in db.execute("SELECT image,address,source_path FROM implementations WHERE mapping_status='mapped'"):
            if relative not in closure_cache:closure_cache[relative]=include_closure(root,relative,texts)
            if closure_cache[relative]&changed_headers:
                db.execute('DELETE FROM implementation_declarations WHERE image=? AND address=?',(image,address))
                affected.add((image,address,relative))
    declaration_ids=defaultdict(list)
    for identifier,path,declaration in db.execute('SELECT name,path,id FROM source_declarations'):
        declaration_ids[identifier].append((declaration,path))
    closure_cache={}
    for image,address,relative in sorted(affected):
        row=db.execute('SELECT mapping_status FROM implementations WHERE image=? AND address=?',(image,address)).fetchone()
        if not row or row[0]!='mapped':continue
        if relative not in closure_cache:closure_cache[relative]=include_closure(root,relative,texts)
        allowed=closure_cache[relative]
        identifiers=[r[0] for r in db.execute('SELECT identifier FROM implementation_identifiers WHERE image=? AND address=?',(image,address))]
        links=[]
        for identifier in identifiers:
            links.extend((image,address,declaration,'lexical_identifier_in_include_closure') for declaration,path in declaration_ids.get(identifier,[]) if path in allowed)
        db.executemany('INSERT OR IGNORE INTO implementation_declarations VALUES(?,?,?,?)',links)
    return len(affected)


def validate_ledger(db,ledger):
    for entry in ledger:
        row=db.execute('SELECT sha256 FROM functions WHERE image=? AND address=?',(entry['image'],entry['address'])).fetchone()
        if not row or row[0]!=entry['sha256']:raise ValueError('Ledger/function identity mismatch: '+entry['image']+':'+hex(entry['address']))


def sync_function_statuses(db,ledger,previous):
    """Synchronize mutable function status from the authoritative ledger"""
    current={(entry['image'],entry['address']):entry['status'] for entry in ledger}
    invalid=sorted(set(current.values())-{'TODO','WIP','DONE','SKIP'})
    if invalid:raise ValueError('Unsupported ledger status: '+', '.join(invalid))
    updated=reset=0
    for (image,address),status in current.items():
        row=db.execute('SELECT status FROM functions WHERE image=? AND address=?',(image,address)).fetchone()
        if row and row[0]!=status:
            db.execute('UPDATE functions SET status=? WHERE image=? AND address=?',(status,image,address));updated+=1
    for image,address in set(previous)-set(current):
        row=db.execute('SELECT status FROM functions WHERE image=? AND address=?',(image,address)).fetchone()
        if row and row[0] in ('WIP','DONE'):
            db.execute("UPDATE functions SET status='TODO' WHERE image=? AND address=?",(image,address));reset+=1
    return dict(updated=updated,reset_removed=reset,ledger_entries=len(current))


def indexed_source_changes(db,root):
    current={source_relative(root,p):sha(p.read_bytes()) for p in source_inventory(root)}
    indexed=dict(db.execute('SELECT path,sha256 FROM source_files'))
    return current,indexed,sorted(path for path in current if indexed.get(path)!=current[path])


def index_needs_refresh(root, database, ledger_path):
    from project_context import ledger_bytes
    if not database.is_file():
        return True
    try:
        with closing(sqlite3.connect(database.as_uri()+'?mode=ro',uri=True)) as db:
            tables={row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            required={'metadata','source_files','implementations',
                      'implementation_identifiers','source_declarations',
                      'implementation_declarations'}
            if not required<=tables:
                return True
            metadata=dict(db.execute('SELECT key,value FROM metadata'))
            if (metadata.get('source_index_parser')!=PARSER_VERSION or
                    metadata.get('source_index_ledger_sha256')!=sha(ledger_bytes(root))):
                return True
            current,indexed,_=indexed_source_changes(db,root)
            return current!=indexed
    except (sqlite3.DatabaseError, ValueError, TypeError, KeyError):
        return True


def find_formatter():
    direct=shutil.which('clang-format')
    if direct:return Path(direct)
    candidates=[]
    for variable in ('ProgramFiles','ProgramFiles(x86)'):
        base=os.environ.get(variable)
        if base:
            candidates.extend(Path(base).glob('Microsoft Visual Studio/2022/*/VC/Tools/Llvm/x64/bin/clang-format.exe'))
            candidates.extend(Path(base).glob('Microsoft Visual Studio/2022/*/VC/Tools/Llvm/bin/clang-format.exe'))
    match=next((path for path in candidates if path.is_file()),None)
    if not match:raise ValueError('clang-format was not found; install the VS LLVM component or add it to PATH')
    return match


def record_array_layout(text, *, regions=None):
    """Keep explicitly braced array elements on separate formatter-stable rows"""
    masked = mask_c(text)
    if re.search(r'\b(?:__LINE__|__COUNTER__)\b', text):
        return text, 0
    newline = '\r\n' if '\r\n' in text else '\n'
    insertions = {}
    tables = 0
    parentheses = 0
    scanned = 0
    for match in re.finditer(r'\b[A-Za-z_]\w*\s*(?:\[[^\]\n]*\]\s*)+\s*=\s*(\{)', masked):
        opening = match.start(1)
        for token in masked[scanned:opening]:
            parentheses += (token == '(') - (token == ')')
        scanned = opening
        if parentheses:
            continue
        try:
            closing = matching(masked, opening)
        except ValueError:
            continue
        if re.search(r'(?m)^\s*#|\\\r?\n', text[opening:closing]):
            continue
        rows, cursor, comma = [], opening + 1, False
        while True:
            while cursor < closing and masked[cursor].isspace():
                cursor += 1
            if cursor == closing:
                break
            if masked[cursor] != '{':
                rows = []
                break
            end = matching(masked, cursor)
            rows.append((cursor, end))
            cursor = end + 1
            while cursor < closing and masked[cursor].isspace():
                cursor += 1
            comma = cursor < closing and masked[cursor] == ','
            if cursor < closing and not comma:
                rows = []
                break
            cursor += comma
        if not rows:
            continue
        if regions is not None:
            regions.append({'start': opening, 'end': closing + 1,
                            'name': re.match(r'\w+', match.group())[0], 'elements': len(rows)})
        changes = {}
        if not comma:
            changes[rows[-1][1] + 1] = ','
        # Older formatters pack long arrays of single nested records
        if len(rows) >= 20:
            for start, end in rows:
                inner = start + 1
                while inner < end and masked[inner].isspace():
                    inner += 1
                if masked[inner:inner + 1] == '{':
                    inner_end = matching(masked, inner)
                    if not masked[inner_end + 1:end].strip():
                        changes[inner_end + 1] = ','
        for offset in [row[0] for row in rows] + [closing]:
            if text[text.rfind('\n', 0, offset) + 1:offset].strip():
                changes[offset] = changes.get(offset, '') + newline
        if changes:
            tables += 1
            for offset, value in changes.items():
                insertions[offset] = insertions.get(offset, '') + value
    for offset, value in sorted(insertions.items(), reverse=True):
        text = text[:offset] + value + text[offset:]
    return text, tables


def format_compound_arguments(text, formatter, style):
    """Use ordinary list layout only for C compound literals inside call arguments"""
    masked = mask_c(text)
    ranges = [];stack = [];cursor = 0
    pattern = r'\(\s*(?:(?:struct|union)\s+)?[A-Za-z_]\w*\s*\)\s*(\{)'
    for match in re.finditer(pattern, masked):
        for offset in range(cursor, match.start()):
            if masked[offset] == '(':
                stack.append(offset)
            elif masked[offset] == ')' and stack:
                stack.pop()
        cursor = match.start()
        if not stack:
            continue
        name = re.search(r'([A-Za-z_]\w*)\s*$', masked[:stack[-1]])
        if not name or name[1] in ('if','while','for','switch','sizeof','_Alignof','_Generic') or name[1].isupper():
            continue
        closing = matching(masked, match.start(1)) + 1
        if re.search(r'(?m)^\s*#|//|\\\r?\n', text[match.start():closing]):
            continue
        if ranges and ranges[-1][1] >= closing:
            continue
        ranges.append((match.start(), closing))
    if not ranges:
        return text
    command = [str(formatter), '--style={BasedOnStyle: InheritParentConfig, AlignArrayOfStructures: None}',
               '--assume-filename=' + str(style.parent / 'compound_arguments.c')]
    for a,b in ranges:
        command += ['--offset=' + str(len(text[:a].encode('utf-8'))),
                    '--length=' + str(len(text[a:b].encode('utf-8')))]
    result = subprocess.run(command, input=text.encode('utf-8'), capture_output=True, check=True,
                            creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0)).stdout.decode('utf-8')
    from refactor_source import tokens
    if tokens(result) != tokens(text):
        raise ValueError('Compound-argument formatter changed tokens/directives')
    return result


def format_sources(root,relative_paths):
    paths=sorted(set(path for path in relative_paths if path.lower().endswith(SOURCE_EXTENSIONS) and (root/path).is_file()))
    style=Path(__file__).resolve().parents[1]/'src/.clang-format'
    if not style.is_file():raise ValueError('Shared clang-format style is missing: '+str(style))
    if not paths:return dict(files=[],trimmed_files=[],formatter=None,style_sha256=sha(style.read_bytes()))
    from project_context import formatting_snapshot, rebind_formatted
    bindings = formatting_snapshot(root, paths)
    trimmed=[];table_files=[];table_count=0
    for relative in paths:
        path=root/relative;raw=path.read_bytes();clean=re.sub(rb'[ \t]+(?=\r?$)',b'',raw,flags=re.M)
        if clean!=raw:trimmed.append(relative)
        laid_out,count=record_array_layout(clean.decode('utf-8'))
        clean=laid_out.encode('utf-8')
        if count:table_files.append(relative);table_count+=count
        if clean!=raw:path.write_bytes(clean)
    formatter=find_formatter();version=subprocess.check_output([str(formatter),'--version'],text=True,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0)).strip()
    subprocess.run([str(formatter),'-i','--style=file:'+str(style),'--',*[str((root/path).resolve()) for path in paths]],check=True,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    compound_files=[]
    for relative in paths:
        path=root/relative;raw=path.read_bytes();text=raw.decode('utf-8')
        formatted=format_compound_arguments(text,formatter,style)
        if formatted!=text:
            path.write_bytes(formatted.encode('utf-8'));compound_files.append(relative)
    rebound = rebind_formatted(root, bindings)
    return dict(files=paths,trimmed_files=trimmed,record_table_files=table_files,record_table_count=table_count,compound_argument_files=compound_files,formatter=version,style_sha256=sha(style.read_bytes()),bindings=rebound)


def rebuild(format_changed=True):
    """Atomically add the derived source index to an otherwise valid analysis database"""
    from xport_project import load_project, project_path
    root,_=load_project();source=project_path('analysis_database','status/analysis.sqlite');temporary=source.with_suffix('.source-index.tmp')
    if temporary.exists():raise ValueError('Unowned source-index temporary database exists: '+str(temporary))
    from project_context import ledger_bytes
    ledger_path=root/'status/translation-ledger.json';ledger_raw=ledger_bytes(root);ledger=json.loads(ledger_raw.decode('utf-8-sig'))['entries'];ledger_sha=sha(ledger_raw)
    original=sqlite3.connect(source.as_uri()+'?mode=ro',uri=True);db=sqlite3.connect(temporary)
    try:
        original.backup(db);db.execute('PRAGMA foreign_keys=ON')
        validate_ledger(db,ledger)
        tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        metadata=dict(db.execute('SELECT key,value FROM metadata'))
        required={'source_files','implementations','implementation_identifiers','source_declarations','implementation_declarations'}
        current=indexed=changed={}
        if required<=tables:
            current,indexed,changed=indexed_source_changes(db,root)
            style=Path(__file__).resolve().parents[1]/'src/.clang-format';style_changed=metadata.get('source_format_style_sha256')!=sha(style.read_bytes())
            if format_changed:
                formatting=format_sources(root,sorted(current) if style_changed else changed)
                current,indexed,changed=indexed_source_changes(db,root)
            else:
                formatting=dict(files=[],trimmed_files=[],formatter=None,style_sha256=sha(style.read_bytes()))
        else:formatting=dict(files=[],trimmed_files=[],formatter=None,style_sha256=sha((Path(__file__).resolve().parents[1]/'src/.clang-format').read_bytes()))
        indexed_mappings={(image,address):source for image,address,source in db.execute('SELECT image,address,source_path FROM implementations')} if required<=tables else {}
        previous_status_identities={(image,address) for image,address in db.execute("SELECT image,address FROM implementations WHERE mapping_basis!='unique_original_address_symbol'")} if required<=tables else set()
        ledger_mappings={(entry['image'],entry['address']):ledger_source(root,entry)[0] for entry in ledger}
        indexed_retirements={(image,address) for image,address in db.execute("SELECT image,address FROM implementations WHERE mapping_status='retired_native_copy'")} if required<=tables else set()
        ledger_retirements={key for key,path in ledger_mappings.items() if path is None}
        mapping_changes=set(indexed_mappings)^set(ledger_mappings)
        mapping_changes.update(key for key in set(indexed_mappings)&set(ledger_mappings) if indexed_mappings[key]!=ledger_mappings[key])
        changed=sorted(set(changed)|{ledger_mappings[key] for key in mapping_changes if key in ledger_mappings and ledger_mappings[key] is not None}) if isinstance(changed,list) else changed
        can_increment=required<=tables and metadata.get('source_index_parser')==PARSER_VERSION and set(current)==set(indexed) and set(indexed_mappings)==set(ledger_mappings) and indexed_retirements==ledger_retirements and all(path.lower().endswith(SOURCE_EXTENSIONS) for path in changed)
        if can_increment:
            removed=set(indexed_mappings)-set(ledger_mappings)
            for image,address in removed:
                db.execute('DELETE FROM implementation_declarations WHERE image=? AND address=?',(image,address))
                db.execute('DELETE FROM implementation_identifiers WHERE image=? AND address=?',(image,address))
                db.execute('DELETE FROM implementations WHERE image=? AND address=?',(image,address))
            affected=incremental_source_refresh(db,root,ledger,changed) if changed else 0
            summary=mapping_summary(db);summary.update(mode='incremental' if changed else 'unchanged',changed_files=changed,affected_functions=affected)
        else:
            db.executescript('''DROP TABLE IF EXISTS implementation_declarations; DROP TABLE IF EXISTS implementation_identifiers;
                                DROP TABLE IF EXISTS implementations; DROP TABLE IF EXISTS source_declarations; DROP TABLE IF EXISTS source_files;''')
            summary=populate(db,root,ledger);summary.update(mode='full',changed_files=sorted(changed) if isinstance(changed,list) else [])
        summary['status_sync']=sync_function_statuses(db,ledger,previous_status_identities)
        db.execute("INSERT OR REPLACE INTO metadata VALUES('schema_version','4')")
        db.execute("INSERT OR REPLACE INTO metadata VALUES('source_index_parser',?)",(PARSER_VERSION,))
        db.execute("INSERT OR REPLACE INTO metadata VALUES('source_index_ledger_sha256',?)",(ledger_sha,))
        if format_changed:db.execute("INSERT OR REPLACE INTO metadata VALUES('source_format_style_sha256',?)",(formatting['style_sha256'],))
        if formatting['formatter']:db.execute("INSERT OR REPLACE INTO metadata VALUES('source_formatter_version',?)",(formatting['formatter'],))
        summary.update(formatted_files=formatting['files'],trimmed_files=formatting['trimmed_files'],formatter=formatting['formatter'],format_style_sha256=formatting['style_sha256'])
        summary['format_binding_transfer'] = formatting.get('bindings', {'rebound': 0, 'requires_review': []})
        db.commit()
        if db.execute('PRAGMA integrity_check').fetchone()[0]!='ok' or db.execute('PRAGMA foreign_key_check').fetchall():raise ValueError('Indexed database validation failed')
    finally:original.close();db.close()
    for attempt in range(8):
        try:
            replace_database(source,temporary)
            break
        except PermissionError:
            if os.name!='nt' or attempt==7:raise
            time.sleep(0.25*(attempt+1))
    return summary


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--rebuild',action='store_true');p.add_argument('--no-format',action='store_true');a=p.parse_args()
    if not a.rebuild:p.error('Use --rebuild to atomically refresh the project source index')
    print(json.dumps(rebuild(format_changed=not a.no_format)))


if __name__=='__main__':main()
