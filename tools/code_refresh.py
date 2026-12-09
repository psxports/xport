"""Run routine post-edit formatting, indexing, build, checks and artifact refresh"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time

from xport_project import artifact_path, load_project, native_executable_path
from xport_process import normalized_environment


def digest(path):
    value=hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda:stream.read(1024*1024),b''):value.update(block)
    return value.hexdigest()


def msbuild_path():
    base=os.environ.get('ProgramFiles(x86)')
    if not base:raise ValueError('ProgramFiles(x86) is unavailable')
    vswhere=Path(base)/'Microsoft Visual Studio/Installer/vswhere.exe'
    installation=subprocess.check_output([str(vswhere),'-latest','-version','[17.0,18.0)','-products','*','-requires','Microsoft.VisualStudio.Component.VC.Tools.x86.x64','-property','installationPath'],text=True,env=normalized_environment(),creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0)).strip()
    path=Path(installation)/'MSBuild/Current/Bin/MSBuild.exe'
    if not path.is_file():raise ValueError('VS2022 MSBuild was not found')
    return path


def process_running(name):
    if os.name!='nt' or not name:return False
    result=subprocess.run(['tasklist','/FI','IMAGENAME eq '+name,'/FO','CSV','/NH'],capture_output=True,text=True,encoding='oem',env=normalized_environment(),creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    if result.returncode:
        stem=name[:-4] if name.lower().endswith('.exe') else name
        literal=stem.replace("'", "''")
        script="try { $names = @(Get-Process -ErrorAction Stop | Select-Object -ExpandProperty ProcessName); if ($names -contains '"+literal+"') { exit 1 }; exit 0 } catch { exit 2 }"
        guard=subprocess.run(['powershell','-NoProfile','-NonInteractive','-Command',script],capture_output=True,env=normalized_environment(),creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        if guard.returncode not in (0,1):raise RuntimeError('Cannot inspect running native processes: tasklist exit '+str(result.returncode)+'; PowerShell exit '+str(guard.returncode))
        return guard.returncode==1
    return any(line.lower().startswith(('"'+name+'"').lower()) for line in result.stdout.splitlines())


class CommandFailure(RuntimeError):
    def __init__(self, argv, exit_code, seconds):
        super().__init__('Command failed with exit code '+str(exit_code)+': '+str(argv[0]))
        self.exit_code=exit_code
        self.seconds=seconds


def run_command(argv,root,log,environment=None):
    started=time.perf_counter();env=normalized_environment(updates=environment)
    result=subprocess.run(argv,cwd=root,env=env,capture_output=True,text=True,errors='replace',creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    log.append('$ '+' '.join(str(x) for x in argv)+'\n'+result.stdout+result.stderr)
    seconds=round(time.perf_counter()-started,3)
    if result.returncode:raise CommandFailure(argv,result.returncode,seconds)
    return dict(seconds=seconds,exit_code=result.returncode)


def write_json(path,value):
    path.parent.mkdir(parents=True,exist_ok=True);temporary=path.with_suffix(path.suffix+'.tmp')
    temporary.write_text(json.dumps(value,indent=2)+'\n',encoding='utf-8');temporary.replace(path)


def refresh_artifacts(root,items):
    from source_context import compact
    result=[]
    for item in items:
        started=time.perf_counter();kind=item['kind'];output=artifact_path(item['output'])
        if kind=='source_context':
            value=compact(item['image'],int(str(item['address']),0),item.get('budget',12000),item.get('full_source',False),
                int(str(item['mips_address']),0) if item.get('mips_address') is not None else None,item.get('source_line'),item.get('pseudo_line'))
        else:raise ValueError('Unknown code_refresh artifact kind: '+kind)
        write_json(output,value)
        result.append(dict(kind=kind,path=output.relative_to(root).as_posix(),sha256=digest(output),seconds=round(time.perf_counter()-started,3)))
    return result


def database_check(path):
    with sqlite3.connect(path.as_uri()+'?mode=ro',uri=True) as db:
        return dict(integrity=db.execute('PRAGMA integrity_check').fetchone()[0],foreign_key_errors=len(db.execute('PRAGMA foreign_key_check').fetchall()))


def source_hygiene(root):
    from source_index import functions
    suppressions=[]
    for path in sorted(list((root/'src').rglob('*.c'))+list((root/'src').rglob('*.cpp'))):
        text=path.read_text(encoding='utf-8-sig')
        for function in functions(text,path.relative_to(root).as_posix()):
            brace=text.find('{',function['start'],function['end']);signature=text[function['start']:brace]
            for match in re.finditer(r'(?m)^\s*\(void\)([A-Za-z_]\w*);\s*$',text[brace:function['end']]):
                name=match.group(1)
                if re.search(r'\b'+re.escape(name)+r'\b',signature):
                    offset=brace+match.start();suppressions.append(dict(path=path.relative_to(root).as_posix(),line=text.count('\n',0,offset)+1,function=function['name'],parameter=name))
    return dict(void_parameter_suppressions=suppressions)


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--no-build',action='store_true');parser.add_argument('--no-tests',action='store_true');parser.add_argument('--no-format',action='store_true');parser.add_argument('--architecture',choices=('x86','x64'))
    parser.add_argument('--keep-going',action='store_true',help='Collect all configured test failures; retain FAIL and skip artifacts/staging after any failure')
    args=parser.parse_args()
    root,project=load_project();settings=project.get('code_refresh',{});started=time.perf_counter();steps={};logs=[];failure=None
    report_path=artifact_path(settings.get('report','status/code-refresh-latest.json'));log_path=artifact_path(settings.get('log','status/code-refresh-latest.log'))
    build=settings.get('build')
    def checkpoint():
        write_json(report_path,dict(version=1,project=project['name'],result='RUNNING',
            seconds=round(time.perf_counter()-started,3),steps=steps,error=None))
        log_path.parent.mkdir(parents=True,exist_ok=True);log_path.write_text('\n'.join(logs),encoding='utf-8')
    try:
        if build and not args.no_build and build.get('configuration', 'Debug') != 'Debug':
            raise ValueError('code_refresh uses Debug; final Release uses build_native --configuration Release')
        if settings.get('source_index',True):
            from source_index import rebuild
            at=time.perf_counter();steps['source_index']=rebuild(format_changed=not args.no_format);steps['source_index']['seconds']=round(time.perf_counter()-at,3)
        else:steps['source_index']={'skipped':True,'reason':'Disabled by project configuration'}
        steps['source_hygiene']=source_hygiene(root)
        if steps['source_hygiene']['void_parameter_suppressions']:raise RuntimeError('Standalone (void)param suppressions are forbidden; configure the compiler unused-parameter warning')
        build=settings.get('build')
        if build and not args.no_build:
            configuration=build.get('configuration','Debug')
            executable=native_executable_path(configuration)
            process=build.get('process_name',executable.name)
            if process_running(process):raise RuntimeError(process+' is running; close the manual game before rebuilding')
            solution=(root/build.get('solution',project['paths']['native_solution'])).resolve()
            command=[str(msbuild_path()),str(solution),'/m','/t:Build','/p:Configuration='+configuration,'/p:Platform='+(args.architecture or build.get('platform','x86')),'/nologo','/verbosity:minimal']
            steps['build']=run_command(command,root,logs)
            steps['build'].update(architecture=args.architecture or build.get('platform','x86'),executable=executable.relative_to(root).as_posix(),sha256=digest(executable))
        if not args.no_tests:
            tests=steps['tests']=[]
            configured=settings.get('tests',[])
            summary=steps['test_summary']=dict(configured=len(configured),executed=0,failed=0,skipped=len(configured),keep_going=args.keep_going)
            for test in configured:
                argv=[sys.executable if value=='{python}' else value for value in test['argv']]
                at=time.perf_counter()
                try:
                    outcome=run_command(argv,root,logs);outcome.update(name=test['name'],result='PASS');tests.append(outcome)
                except Exception as error:
                    tests.append(dict(name=test['name'],result='FAIL',exit_code=getattr(error,'exit_code',None),
                                      seconds=getattr(error,'seconds',round(time.perf_counter()-at,3)),
                                      error=type(error).__name__+': '+str(error)))
                    summary['failed']+=1
                    if not args.keep_going:raise
                finally:
                    summary.update(executed=len(tests),skipped=len(configured)-len(tests))
                    checkpoint()
            if summary['failed']:raise RuntimeError(str(summary['failed'])+' configured test(s) failed; see recorded test results')
        steps['artifacts']=refresh_artifacts(root,settings.get('artifacts',[]))
        from project_context import queue
        steps['translation_queue']=queue(root,project,limit=1)['counts']
        database=(root/project['paths']['analysis_database']).resolve();steps['database']=database_check(database)
        if steps['database']['integrity']!='ok' or steps['database']['foreign_key_errors']:raise RuntimeError('SQLite validation failed')
        from xport_project import stage_sources
        steps['git_index'] = stage_sources(root)
    except Exception as error:
        failure=type(error).__name__+': '+str(error)
    report=dict(version=1,project=project['name'],result='FAIL' if failure else 'PASS',seconds=round(time.perf_counter()-started,3),steps=steps,error=failure)
    write_json(report_path,report);log_path.parent.mkdir(parents=True,exist_ok=True);log_path.write_text('\n'.join(logs),encoding='utf-8')
    from project_context import put
    references=[report_path.relative_to(root).as_posix(),'xport-project.json']
    if steps.get('build',{}).get('executable'):
        references.append(steps['build']['executable'])
    put(root,project,key='code-refresh',kind='check',subsystem='integration',
        summary='Code refresh '+report['result']+'; native build '+('executed' if 'build' in steps else 'not run')+
                '; configured tests '+('executed' if steps.get('tests') else 'not run'),
        scope='Only the indexing, build, tests and artifacts listed in the report; no implicit gameplay/pixel/PCM proof',
        configuration=json.dumps(build or {},sort_keys=True),evidence=references,
        next_step=failure or '')
    print(json.dumps(dict(result=report['result'],seconds=report['seconds'],report=str(report_path),log=str(log_path),error=failure)))
    if failure:raise SystemExit(1)


if __name__=='__main__':main()
