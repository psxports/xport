"""Summarize saved cleanup candidates without another frontend pass"""
from collections import Counter, defaultdict
from pathlib import Path
import hashlib
import re


def literal_observations(analyzer, groups):
    """Bind physical suffix tokens to active AST contexts without accepting edits"""
    from refactor_source import TOKEN
    from refactor_c_integer import physical_span
    data=analyzer.data; rows={}; directives=[];offset=0;continued=False
    for line in data.splitlines(keepends=True):
        directive=continued or line.lstrip().startswith((b'#',b'%:'))
        if directive:directives.append((offset,offset+len(line)))
        continued=directive and line.rstrip(b'\r\n').endswith(b'\\');offset+=len(line)
    for token in re.compile(TOKEN.pattern.encode()).finditer(data):
        if token.lastgroup != 'number' or not re.fullmatch(
                rb'(?:0[xX][0-9A-Fa-f]+|0[bB][01]+|[0-9]+)(?:[uU][lL]{0,2}|[lL]{1,2}[uU])',token.group()):continue
        a,b=token.span();rows[a,b]=dict(span=[a,b],token=token.group().decode(),
            line=data[:a].count(b'\n')+1,contexts=set(),macros=set(),reasons=set(),types=set())
        if any(c<=a<d for c,d in directives):rows[a,b]['contexts'].add('preprocessor_directive')
    seen=set()
    def visit(node,parents=()):
        key=node.get('id',id(node))
        if key in seen:return
        seen.add(key)
        if node.get('kind')=='IntegerLiteral':
            span=analyzer.span(node);macro=False
            if not span:
                where=node.get('range',{});first,last=where.get('begin',{}),where.get('end',{})
                if all(n.get('expansionLoc',{}).get('isMacroArgExpansion') for n in (first,last)):
                    span=physical_span(dict(range=dict(begin=first.get('spellingLoc',{}),end=last.get('spellingLoc',{}))),analyzer.source)
                    macro=True
            if span in rows:
                row=rows[span];row['types'].add(node.get('type',{}).get('desugaredQualType',node.get('type',{}).get('qualType','unknown')))
                parent=next((p for p in reversed(parents) if p.get('kind') not in ('ImplicitCastExpr','ParenExpr','ConstantExpr')),None)
                context=parent.get('kind','unknown') if parent else 'unknown'
                if parent and parent.get('opcode'):context+=':'+parent['opcode']
                row['contexts'].add(context)
                if macro:
                    row['contexts'].add('macro_argument')
                    loc=node['range']['begin']['expansionLoc'];start=loc.get('offset',-1)
                    if start>=0 and 'includedFrom' not in loc and ('file' not in loc or Path(loc['file']).resolve()==analyzer.source.resolve()):
                        name=re.match(rb'[A-Za-z_]\w*',data[start:])
                        if name:row['macros'].add(name.group().decode())
                function=next((p.get('name') for p in reversed(parents) if p.get('kind')=='FunctionDecl'),None)
                if function:row['function']=function
        for child in node.get('inner',[])+node.get('array_filler',[]):visit(child,parents+(node,))
    for function in analyzer.functions:visit(function)
    for declaration in analyzer.tree.get('inner',[]):
        if declaration.get('kind')=='VarDecl' and declaration.get('init') and analyzer.span(declaration):visit(declaration)
    proposed={tuple(e[:2]) for g in groups if g['rule']=='unsigned_literal_suffix' for e in g['edits']}
    for span,row in rows.items():
        if span in proposed:row['reasons'].add('proposed_by_profile')
        else:
            row['reasons'].update(analyzer.literal_deferrals.get(span,()))
            if 'macro_argument' in row['contexts']:row['reasons'].add('macro_spelling_boundary')
            if not row['contexts']:row['contexts'].add('not_observed_in_retained_ast')
            if not row['reasons']:row['reasons'].add('not_proposed_by_selected_rule')
        for key in ('contexts','macros','reasons','types'):row[key]=sorted(row[key])
    return list(rows.values())


def literal_summary(report,project,limit=10):
    """Merge profile observations of suffix spellings in one saved source scope"""
    if limit<0:raise ValueError('Negative review limit')
    if 'unsigned_literal_suffix' not in report.get('enabled_rules',[]):
        return dict(available=False,reason='unsigned_literal_suffix analysis was disabled',tokens=None)
    if not report.get('passes'):return dict(available=False,reason='No completed analysis pass',tokens=None)
    sources=report['passes'][-1].get('sources',[])
    if any(s.get('literal_review') is None for s in sources):
        return dict(available=False,reason='Saved report lacks literal observations;not an empty inventory',tokens=None)
    project=Path(project).resolve();unique={};stale=[];observations=0
    for source in sources:
        path=(project/source['source']).resolve()
        if not path.is_relative_to(project) or not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest()!=source.get('source_sha256'):
            stale.append(source['source'])
        selected={tuple(edit[:2]) for g in source.get('groups',[]) if g.get('rule')=='unsigned_literal_suffix' for edit in g['edits']}
        for item in source['literal_review']:
            observations+=1;key=(source['source'],*item['span'])
            row=unique.setdefault(key,dict(item,source=source['source'],contexts=set(),reasons=set(),macros=set(),types=set()))
            for name in ('contexts','reasons','macros','types'):row[name].update(item.get(name,[]))
            if 'proposed_by_profile' in item.get('reasons',[]) and tuple(item['span']) not in selected:
                row['reasons'].add('not_selected_by_consensus_or_overlap')
    counts=Counter();examples=defaultdict(list);reasons=Counter();contexts=Counter();macros=Counter()
    for key,row in sorted(unique.items()):
        group=(tuple(sorted(row['reasons'])),tuple(sorted(row['contexts'])),tuple(sorted(row['macros'])))
        counts[group]+=1;reasons.update(row['reasons']);contexts.update(row['contexts']);macros.update(row['macros'])
        if len(examples[group])<2:examples[group].append({k:row[k] for k in ('source','line','token','function') if k in row})
    ranked=sorted(counts,key=lambda g:(-counts[g],str(g)))
    return dict(available=True,report_state=report.get('state'),tokens=len(unique),observations=observations,
        source_freshness='stale' if stale else 'matched',stale_sources=stale,frontend_inputs='not_rechecked',
        incomplete=bool(report.get('frontend_errors') or report.get('header_drift')),
        reason_counts=dict(reasons.most_common()),context_counts=dict(contexts.most_common()),macro_counts=dict(macros.most_common()),
        groups=[dict(tokens=counts[g],reasons=list(g[0]),contexts=list(g[1]),macros=list(g[2]),examples=examples[g]) for g in ranked[:limit]],
        omitted_groups=max(0,len(ranked)-limit),
        limits='Physical suffix-token inventory,not redundant-code count;owned free-function/initializer AST contexts and recorded rule barriers only;absence does not prove inactive code;macro labels are not safety proofs;counts overlap across contexts')


def relay_summary(report, project, limit=10):
    if limit < 0:
        raise ValueError('Negative review limit')
    if 'local_value_forwarding' not in report.get('enabled_rules', []):
        return dict(available=False, reason='local_value_forwarding analysis was disabled', candidates=None)
    if not report.get('passes'):
        return dict(available=False, reason='No completed analysis pass', candidates=None)
    sources = report['passes'][-1].get('sources', [])
    project = Path(project).resolve()
    stale = []
    for row in sources:
        path = (project / row['source']).resolve()
        if (not path.is_relative_to(project) or not path.is_file()
                or hashlib.sha256(path.read_bytes()).hexdigest() != row.get('source_sha256')):
            stale.append(row['source'])
    observations = report.get('relay_review')
    if observations is None:
        observations = [dict(item, source=s['source']) for s in sources for item in s.get('relay_review', [])]
    unique = {}
    for row in observations:
        key = tuple(row.get(k) for k in ('source', 'function', 'variable', 'line'))
        entry = unique.setdefault(key, dict(row, reasons=set(), producer_kinds=set()))
        entry['reasons'].update(row.get('reasons', []))
        entry['producer_kinds'].update(row.get('producer_kinds', []))
    counts = Counter()
    reason_counts = Counter()
    examples = defaultdict(list)
    for key, row in sorted(unique.items(), key=lambda item: tuple(str(v) for v in item[0])):
        reasons = tuple(sorted(row['reasons'])) or ('not_classified',)
        reason_counts.update(reasons)
        group = (reasons, tuple(sorted(row['producer_kinds'])), row['definitions'], row['reads'])
        counts[group] += 1
        if len(examples[group]) < 2:
            examples[group].append(dict(source=row['source'], function=row['function'], variable=row['variable'],
                                        line=row['line'], producer=(row.get('producers') or [''])[0][:120]))
    ranked = sorted(counts, key=lambda group: (-counts[group], str(group)))
    return dict(available=True, report_state=report.get('state'), observations=len(observations),
                candidates=len(unique), source_freshness='stale' if stale else 'matched',
                scope='Private integer locals with1..8 references and1..4 reads; candidate heuristic, not all locals',
                stale_sources=stale, frontend_inputs='not_rechecked',
                incomplete=bool(report.get('frontend_errors') or report.get('header_drift')),
                reason_counts=dict(reason_counts.most_common()),
                groups=[dict(reasons=list(g[0]), producer_kinds=list(g[1]), definitions=g[2], reads=g[3],
                             candidates=counts[g], examples=examples[g]) for g in ranked[:limit]],
                omitted_groups=max(0, len(ranked)-limit),
                limits='Candidate triage only; reasons describe conservative rule barriers, not semantic necessity or safe-edit approval')
