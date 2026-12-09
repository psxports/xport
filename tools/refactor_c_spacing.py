"""Compact selected C function bodies with a complete lexical identity check"""
import hashlib
import re
from pathlib import Path
import subprocess

from refactor_source import functions, tokens, TOKEN


def record_array_requests(project, sources, headers=()):
    """Format only explicit aggregate-array initializers through the shared style"""
    from source_index import record_array_layout, find_formatter, mask_c, matching
    from project_context import editorial_equal
    formatter = find_formatter()
    style = Path(__file__).resolve().parents[1] / 'src/.clang-format'
    style_sha = hashlib.sha256(style.read_bytes()).hexdigest()
    command = [str(formatter), '--style=file:' + str(style), '--assume-filename=rows.c']
    requests, tables, deferred, cache = [], [], [], {}

    def calls(text):
        masked = mask_c(text)
        return [text[start:matching(masked, start, '(', ')') + 1]
                for match in re.finditer(r'\b[A-Za-z_]\w*\s*(\()', masked)
                for start in [match.start(1)]]

    for source in sources:
        raw = source.read_bytes();text = raw.decode('utf-8').replace('\r\n', '\n')
        if not editorial_equal(raw, raw, tuple(headers)):
            deferred.append(dict(source=source.relative_to(project).as_posix(), reason='Source-location-sensitive input; preserved'))
            continue
        regions = [];record_array_layout(text, regions=regions)
        selected = [];end = -1
        for region in regions:
            if region['start'] >= end:
                selected.append(region);end = region['end']
        edits = []
        relative = source.relative_to(project).as_posix()
        for region in selected:
            a, b = region['start'], region['end'];old = text[a:b]
            wrapper = 'const X rows[] = ' + old + ';\n'
            laid, _ = record_array_layout(wrapper)
            if laid not in cache:
                formatted = subprocess.run(command, input=laid, text=True, capture_output=True, check=True).stdout
                again = subprocess.run(command, input=formatted, text=True, capture_output=True, check=True).stdout
                if again != formatted or record_array_layout(formatted)[1]:
                    raise ValueError('Record-array formatter is not idempotent')
                cache[laid] = formatted
            formatted = cache[laid]
            if not editorial_equal(laid.encode(), formatted.encode(), (*headers, raw)) or calls(laid) != calls(formatted):
                deferred.append(dict(source=relative, name=region['name'], reason='Spelling-sensitive initializer; preserved'))
                continue
            opening = formatted.index('{');closing = matching(mask_c(formatted), opening)
            indent = re.match(r'[ \t]*', text[text.rfind('\n', 0, a) + 1:a])[0]
            lines = formatted[opening:closing + 1].splitlines()
            new = lines[0] + ''.join('\n' + indent + line for line in lines[1:])
            if new != old:
                edits.append((a, b, new));tables.append(dict(source=relative, **region))
        after = text
        for a,b,new in reversed(edits):after = after[:a] + new + after[b:]
        if after != text:
            requests.append({'source': relative, 'sha256': hashlib.sha256(raw).hexdigest(),
                             'scopes': [{'replacements': [{'old': text, 'new': after, 'count': 1}]}]})
    if hashlib.sha256(style.read_bytes()).hexdigest() != style_sha:
        raise ValueError('Shared formatter style changed during planning')
    return requests, dict(tables=tables, deferred=deferred, formatter=str(formatter),
                          style_sha256=style_sha, idempotent=True)


def expand_deleted_lines(raw, group):
    if group.get('preserve_line_counts'):
        return group
    edits=[]
    for a,b,text in group['edits']:
        if not text:
            start=raw.rfind(b'\n',0,a)+1;end=raw.find(b'\n',b)
            end=len(raw) if end<0 else end
            if not raw[start:a].strip(b' \t\r') and not raw[b:end].strip(b' \t\r'):
                a,b=start,min(len(raw),end+1)
        edits.append([a,b,text])
    return dict(group,edits=edits)


def compact_function(fragment):
    if re.search(r'\b(?:__LINE__|__COUNTER__)\b|(?m:^\s*#)',fragment) or '\\\n' in fragment:
        return fragment,0
    protected=[m.span() for m in TOKEN.finditer(fragment) if m.lastgroup in ('comment','literal')]
    removals=[]
    for match in re.finditer(r'(?m)^[ \t]*\n',fragment):
        a,b=match.span()
        if not any(a<d and c<b for c,d in protected):
            removals.append((a,b))
    after=fragment
    for a,b in reversed(removals):
        after=after[:a]+after[b:]
    if tokens(fragment)!=tokens(after):
        raise ValueError('Spacing changed C tokens or directives')
    return after,len(removals)


def spacing_requests(project,sources,selected=None):
    requests=[];removed=0;changed=0
    for source in sources:
        raw=source.read_bytes();text=raw.decode('utf-8').replace('\r\n','\n');scopes=[]
        relative=source.relative_to(project).as_posix()
        names=None if selected is None else selected.get(relative,[])
        for fn in functions(text,relative):
            if names is not None and fn['name'] not in names:
                continue
            before=text[fn['start']:fn['end']];after,count=compact_function(before)
            if count:
                scopes.append({'symbol':fn['name'],'replacements':[{'old':before,'new':after,'count':1}]})
                removed+=count;changed+=1
        if scopes:
            requests.append({'source':relative,'sha256':hashlib.sha256(raw).hexdigest(),'scopes':scopes})
    return requests,{'removed_blank_lines':removed,'functions':changed,'files':len(requests)}
