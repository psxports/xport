"""Inventory negative return sentinels and their signature/observer boundaries"""
from refactor_c_integer import walk, unwrap, integer


def return_sign_observations(analyzer, function):
    from refactor_c_cleanup import ref, constant, assignment
    def text(node):
        value=analyzer.text(node)
        return value[:240] if value else value
    result_name=analyzer.type_name(function).split('(',1)[0].strip()
    result=integer({'qualType':result_name})
    if not result or result.signed or result.bits not in (8,16,32,64):return []
    maximum=(1<<result.bits)-1
    def sentinel(expression):
        leaf=unwrap(expression)
        if constant(leaf)==maximum:return True
        domain=integer(leaf.get('type'))
        return (domain and (domain.signed or domain.bits>=result.bits)
                and leaf.get('kind')=='UnaryOperator' and len(leaf.get('inner',[]))==1
                and ((leaf.get('opcode')=='-' and constant(leaf['inner'][0])==1)
                     or (leaf.get('opcode')=='~' and constant(leaf['inner'][0])==0)))
    definitions=[]
    for node,parents in walk(function):
        if any(p.get('kind') in ('LambdaExpr','CXXMethodDecl','BlockDecl') for p in parents):continue
        pair=assignment(node)
        if (len(pair)==2 and ref(pair[0]) and integer(pair[0].get('type'))
                and integer(pair[0]['type']).bits==result.bits and sentinel(pair[1])):
            definitions.append((node,ref(pair[0]),pair[1]))
        elif (node.get('kind')=='VarDecl' and node.get('init') and len(node.get('inner',[]))==1
              and integer(node.get('type')) and integer(node['type']).bits==result.bits
              and sentinel(node['inner'][0])):
            producer=next((p for p in reversed(parents) if p.get('kind')=='DeclStmt'),None)
            if producer:definitions.append((producer,node['id'],node['inner'][0]))
    flow=None
    sentinels=[];other_returns=[]
    for node,parents in walk(function):
        if node.get('kind')!='ReturnStmt' or len(node.get('inner',[]))!=1:continue
        if any(p.get('kind') in ('LambdaExpr','CXXMethodDecl','BlockDecl') for p in parents):continue
        expression=node['inner'][0];origins=[(node,expression)] if sentinel(expression) else []
        identifier=ref(expression)
        if identifier and any(key==identifier for _,key,_ in definitions):
            from refactor_c_flow import ValueFlow
            if flow is None:flow=ValueFlow(function)
            if flow.valid:
                origins.extend((producer,value) for producer,key,value in definitions
                               if key==identifier and unwrap(expression).get('id') in (flow.reads(producer,key) or ()))
        for producer,value in origins:
            span=analyzer.span(producer)
            sentinels.append({'line':analyzer.data[:span[0]].count(b'\n')+1 if span else None,
                              'expression':text(value),'physical':span is not None,
                              'source':'return' if producer is node else 'returned_local_definition'})
        if not origins:other_returns.append(text(expression))
    if not sentinels:return []
    declarations=[n for n in analyzer.nodes.values() if n.get('kind')=='FunctionDecl'
                  and n.get('name')==function['name'] and analyzer.type_name(n)==analyzer.type_name(function)]
    identifiers={n['id'] for n in declarations};observers=[];indirect=[]
    for identifier in identifiers:
        for use in analyzer.refs.get(identifier,[]):
            parents=analyzer.parents.get(use['id'],())
            call=next((p for p in reversed(parents) if p.get('kind')=='CallExpr'
                       and p.get('inner') and ref(p['inner'][0]) in identifiers),None)
            span=analyzer.span(use)
            row={'line':analyzer.data[:span[0]].count(b'\n')+1 if span else None}
            if call:
                chain=analyzer.parents.get(call['id'],())
                observer=next((p for p in reversed(chain) if p.get('kind') not in ('ImplicitCastExpr','ParenExpr')),None)
                row.update(kind=observer.get('kind') if observer else None,
                           expression=text(observer) if observer else None,
                           type=analyzer.type_name(observer) if observer and observer.get('type') else None)
                observers.append(row)
            else:indirect.append(row)
    span=analyzer.span(function)
    return [{'function':function['name'],'category':'return_signedness',
             'line':analyzer.data[:span[0]].count(b'\n')+1 if span else None,
             'return_type':result_name,'bits':result.bits,'sentinels':sentinels,
             'other_returns':other_returns,'direct_observers':observers,'address_observers':indirect,
             'external_linkage':function.get('storageClass')!='static',
             'automatic_type_change':False,
             'reason':'unsigned result returns all-one/negative-one sentinel; index/error contract may require a signed result',
             'action':'Review all return ranges, project-wide declarations/callers, stored result signs, sentinel comparisons, bitmasks and function-pointer ABI; migrate the complete error-result contract to signed/-1 together when proved. An all-one callback mask alone is not proof of an index/error result',
             'limits':'Current translation-unit observations only; external callers and indirect targets require indexed whole-project review; no signature or literal changed'}]
