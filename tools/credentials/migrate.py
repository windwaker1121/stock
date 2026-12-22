#!/usr/bin/env python3
"""Local-only credential extraction. Source values never leave this process."""
import argparse
import ast
import configparser
import io
import json
import os
from pathlib import Path
import re
import shutil
import tokenize
import warnings

SENSITIVE = re.compile(r'password|passwd|pwd|token|api_?key|api_?secret|webhook|authorization|notifylist|person_id|ca_path', re.I)
DB_NAMES = {'host':'POSTGRES_HOST','port':'POSTGRES_PORT','dbname':'POSTGRES_DB',
            'database':'POSTGRES_DB','user':'POSTGRES_USER','password':'POSTGRES_PASSWORD',
            'sslmode':'POSTGRES_SSLMODE'}
ALIASES = {'DB_HOST':'POSTGRES_HOST','DB_PORT':'POSTGRES_PORT','DB_NAME':'POSTGRES_DB',
           'DB_USER':'POSTGRES_USER','DB_PASSWORD':'POSTGRES_PASSWORD'}

def env_key(name):
    return re.sub(r'[^A-Z0-9_]', '_', name.upper()).strip('_')

class Migration:
    def __init__(self, source, output):
        self.source, self.output = Path(source).resolve(), Path(output).resolve()
        self.values, self.locations, self.excluded = {}, [], []
        self.known_secrets = set()

    def register(self, key, value, secret=True, authoritative=False):
        key = env_key(key)
        value = str(value)
        if secret and value: self.known_secrets.add(value)
        if key not in self.values or self.values[key] == value:
            self.values[key] = value
            return key
        if authoritative: return key
        base, i = key, 2
        while key in self.values and self.values[key] != value:
            key = base + '_' + str(i); i += 1
        self.values[key] = value
        return key

    def transform(self, text, relative):
        if relative.parts[0] == 'subscription_watch' and relative.name.startswith('test_'):
            return text  # Existing notification tests use synthetic credentials.
        with warnings.catch_warnings():
            warnings.simplefilter('ignore', SyntaxWarning)
            tree = ast.parse(text)
        raw = text.encode('utf-8')
        lines = raw.splitlines(keepends=True)
        offsets=[0]
        for line in lines: offsets.append(offsets[-1]+len(line))
        edits = {}
        def bounds(node):
            return offsets[node.lineno-1]+node.col_offset, offsets[node.end_lineno-1]+node.end_col_offset
        def replace(node, code, key=None):
            start,end=bounds(node)
            if (start,end) not in edits:
                edits[start,end]=code.encode()
                if key:self.locations.append({'file':str(relative),'line':node.lineno,'variable':key})
        def extract(node, key, secret=True, authoritative=False):
            if not isinstance(node,ast.Constant) or not isinstance(node.value,(str,int)):return
            if isinstance(node.value,str) and not node.value: return
            if isinstance(node.value,str) and node.value.startswith('https://discord.com/api/webhooks/test'):
                return  # Existing synthetic unit-test fixture, not a credential.
            k=self.register(key,node.value,secret,authoritative)
            expr='_stock_env.required({!r})'.format(k)
            if isinstance(node.value,int):expr='int('+expr+')'
            replace(node,expr,k)
        def extract_literals(node,key):
            if isinstance(node,ast.Constant):extract(node,key)
            elif isinstance(node,(ast.List,ast.Tuple)):
                for value in node.elts:extract(value,key)
        db_file=any(isinstance(n,ast.Import) and any(a.name=='psycopg2' for a in n.names) for n in tree.body)
        for node in ast.walk(tree):
            if isinstance(node,ast.Assign):
                names=[n.id for target in node.targets for n in ast.walk(target) if isinstance(n,ast.Name)]
                for name in names:
                    if db_file and name.lower() in DB_NAMES and isinstance(node.value,ast.Constant):
                        # All legacy PostgreSQL clients now use the same explicit local connection contract.
                        key=DB_NAMES[name.lower()]
                        extract(node.value,key,secret=name.lower() in ('password','user'),authoritative=True)
                    elif SENSITIVE.search(name) and not name.endswith('_ENV'):
                        key='DISCORD_WEBHOOK_TOKEN' if name=='discord_webhook_api' else env_key(name)
                        extract_literals(node.value,key)
            elif isinstance(node,ast.Call):
                func=ast.unparse(node.func)
                if func.endswith(('os.getenv','os.environ.get')) and node.args and isinstance(node.args[0],ast.Constant):
                    key=node.args[0].value
                    if isinstance(key,str) and (SENSITIVE.search(key) or key in ALIASES or key.startswith('POSTGRES_')):
                        canonical=ALIASES.get(key,key)
                        default=node.args[1] if len(node.args)>1 else next((k.value for k in node.keywords if k.arg=='default'),None)
                        if isinstance(default,ast.Constant) and isinstance(default.value,(str,int)):
                            self.register(canonical,default.value,secret=bool(SENSITIVE.search(key)),authoritative=True)
                        self.values.setdefault(canonical,'')
                        replace(node,'_stock_env.required({!r})'.format(canonical),canonical)
                for kw in node.keywords:
                    if kw.arg and SENSITIVE.search(kw.arg):
                        key='LINE_NOTIFY_TOKEN' if func=='Line' and kw.arg=='token' else env_key(kw.arg)
                        extract(kw.value,key)
                if func in ('LineBotApi','WebhookHandler') and node.args:extract(node.args[0],'LINE_BOT_TOKEN')
                if func.endswith('Webhook.partial'):
                    if node.args:extract(node.args[0],'DISCORD_WEBHOOK_ID',False)
                    if len(node.args)>1:extract(node.args[1],'DISCORD_WEBHOOK_TOKEN')
                if func=='api.login':
                    for value,key in zip(node.args,['BROKER_LOGIN_ACCOUNT','BROKER_LOGIN_PASSWORD']):extract(value,key)
                if func=='ConfigParser' and not node.args and not node.keywords:
                    replace(node,'ConfigParser(interpolation=None)')
                if func=='config.read' and node.args and isinstance(node.args[0],ast.Constant) and str(node.args[0].value).endswith('config.ini'):
                    replace(node,'_stock_env.broker_config(config)','BROKER_API_KEY')
                if func in ('psycopg2.connect','pg.connect') and node.args:
                    # Preserve existing keyword-based clients (e.g. the separate Optuna database).
                    replace(node,func+'(**_stock_env.postgres_kwargs())','POSTGRES_PASSWORD')
            elif isinstance(node,ast.Dict):
                for key,value in zip(node.keys,node.values):
                    if isinstance(key,ast.Constant) and isinstance(key.value,str):
                        if db_file and key.value in DB_NAMES:extract(value,DB_NAMES[key.value],secret=key.value in ('password','user'),authoritative=True)
                        elif SENSITIVE.search(key.value):
                            name='NOTION_AUTHORIZATION' if relative.name=='update_notion.py' and key.value.lower()=='authorization' else env_key(key.value)
                            extract(value,name)
            elif isinstance(node,ast.Constant) and isinstance(node.value,str):
                value=node.value
                if '\n' in value and re.search(r'Line\(token=|(?:password|passwd)\s*=\s*[\'\"]',value,re.I):
                    replace(node,repr('Archived credential-bearing code omitted; configure .env.'))
                    continue
                if re.search(r'https://[^\s]+/api/webhooks/|^Bearer\s+\S{8,}',value):extract(node,'SERVICE_CREDENTIAL')
                if re.search(r'[?&](?:api[_-]?key|token|apiToken)=',value,re.I):extract(node,'SERVICE_URL')
                if value.endswith(('.p12','.pfx')):extract(node,'BROKER_CERT_PATH',False)
                if value=='credentials.json':
                    self.values.setdefault('GOOGLE_APPLICATION_CREDENTIALS',str(self.source / relative.parent / value))
                    replace(node,"_stock_env.required('GOOGLE_APPLICATION_CREDENTIALS')",'GOOGLE_APPLICATION_CREDENTIALS')
        # Remove credential-bearing comments, including inactive historical assignments.
        for tok in tokenize.generate_tokens(io.StringIO(text).readline):
            if tok.type==tokenize.COMMENT and (SENSITIVE.search(tok.string) or re.search(r'Bearer|/api/webhooks/',tok.string)):
                row,col=tok.start; endrow,endcol=tok.end
                a=offsets[row-1]+len(text.splitlines()[row-1][:col].encode())
                b=offsets[endrow-1]+len(text.splitlines()[endrow-1][:endcol].encode())
                edits[a,b]=b'# Credential-related historical comment removed.'
        # An outer replacement intentionally supersedes edits nested inside it.
        selected=[]
        for (start,end),value in sorted(edits.items(),key=lambda item:(item[0][0],-item[0][1])):
            if selected and start<selected[-1][1]:continue
            selected.append((start,end,value))
        for start,end,value in reversed(selected):raw=raw[:start]+value+raw[end:]
        result=raw.decode()
        if '_stock_env.' in result:
            # Preserve shebang/encoding/docstring and future-import placement.
            with warnings.catch_warnings():
                warnings.simplefilter('ignore',SyntaxWarning)
                updated=ast.parse(result)
            at=0
            if updated.body and isinstance(updated.body[0],ast.Expr) and isinstance(updated.body[0].value,ast.Constant) and isinstance(updated.body[0].value.value,str):at=updated.body[0].end_lineno
            for n in updated.body:
                if isinstance(n,ast.ImportFrom) and n.module=='__future__':at=n.end_lineno
            content=result.splitlines(keepends=True)
            while at<len(content) and content[at].startswith('#'):at+=1
            bootstrap='import stock_env as _stock_env\n'
            if '**_stock_env.postgres_kwargs()' in result:
                bootstrap+='_stock_env.postgres_kwargs()  # Validate before legacy retry handlers.\n'
            content.insert(at,bootstrap)
            result=''.join(content)
        with warnings.catch_warnings():
            warnings.simplefilter('ignore', SyntaxWarning)
            ast.parse(result)
        return result

    def run(self):
        from stock_env import parse_env, dump_env
        if self.output.exists():raise ValueError('Output already exists; refusing overwrite')
        if self.source==self.output or self.source in self.output.parents:raise ValueError('Output must be outside source')
        # Root settings take precedence over legacy defaults. Values stay local.
        env=self.source/'.env'
        original_keys=set()
        if env.exists():
            for key,value in parse_env(env.read_text()).items():
                self.register(ALIASES.get(key,key),value,secret=bool(SENSITIVE.search(key)))
                original_keys.add(ALIASES.get(key,key))
        ini=self.source/'compose/finlab/notebooks/config.ini'
        if ini.exists():
            config=configparser.ConfigParser(interpolation=None);config.read(str(ini))
            for section,option,key in [('Core','Entry','BROKER_ENTRY'),('Cert','Path','BROKER_CERT_PATH'),('Api','Key','BROKER_API_KEY'),('Api','Secret','BROKER_API_SECRET'),('User','Account','BROKER_ACCOUNT')]:
                if config.has_option(section,option):
                    value=config.get(section,option)
                    if key=='BROKER_CERT_PATH' and value and not Path(value).is_absolute():value=str(ini.parent/value)
                    self.values[key]=value
        self.values.setdefault('POSTGRES_HOST','127.0.0.1')
        self.values.setdefault('POSTGRES_PORT','5433')
        self.values.setdefault('POSTGRES_DB','finlab')
        self.values.setdefault('POSTGRES_USER','finlab')
        self.values.setdefault('POSTGRES_SSLMODE','prefer')
        self.output.mkdir(mode=0o700,parents=True)
        copied=[]
        for path in sorted(self.source.rglob('*.py')):
            if path.is_symlink() or any(p in ('__pycache__','.git','.ipynb_checkpoints') for p in path.parts):continue
            rel=path.relative_to(self.source)
            target=self.output/rel;target.parent.mkdir(parents=True,exist_ok=True)
            target.write_text(self.transform(path.read_text(),rel))
            copied.append(str(rel))
        self.values.setdefault('POSTGRES_PASSWORD','')
        used=set(DB_NAMES.values()) | original_keys
        used.update(('BROKER_ENTRY','BROKER_CERT_PATH','BROKER_API_KEY','BROKER_API_SECRET','BROKER_ACCOUNT'))
        for rel in copied:
            with warnings.catch_warnings():
                warnings.simplefilter('ignore',SyntaxWarning)
                tree=ast.parse((self.output/rel).read_text())
            for node in ast.walk(tree):
                if isinstance(node,ast.Call) and isinstance(node.func,ast.Attribute) and isinstance(node.func.value,ast.Name) and node.func.value.id=='_stock_env' and node.func.attr in ('required','optional'):
                    if node.args and isinstance(node.args[0],ast.Constant):used.add(node.args[0].value)
        self.values={key:value for key,value in self.values.items() if key in used}
        self.locations=[item for item in self.locations if item['variable'] in used]
        # There is intentionally no copy of source .env, certificates, JSON, models or database files.
        envtext=dump_env(self.values)
        fd=os.open(str(self.output/'.env'),os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        with os.fdopen(fd,'w') as stream:stream.write(envtext)
        example={key:('127.0.0.1' if key=='POSTGRES_HOST' else '5433' if key=='POSTGRES_PORT' else 'finlab' if key in ('POSTGRES_DB','POSTGRES_USER') else 'prefer' if key=='POSTGRES_SSLMODE' else '') for key in self.values}
        (self.output/'.env.example').write_text(dump_env(example))
        shutil.copyfile(Path(__file__).with_name('stock_env.py'),self.output/'stock_env.py')
        manifest={'source':'local-stock','python_files':copied,'replacements':self.locations,
                  'environment_keys':sorted(self.values),'source_modified':False,
                  'scope':'Python source only; original containers, scripts, binary credentials and data not copied.'}
        (self.output/'migration-manifest.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2)+'\n')
        return manifest

def main():
    parser=argparse.ArgumentParser();parser.add_argument('--source',required=True);parser.add_argument('--output',required=True)
    args=parser.parse_args()
    try:
        report=Migration(args.source,args.output).run()
    except Exception as exc:
        # Never print exception payloads: parsers and I/O libraries may include source text.
        parser.exit(1,'Migration failed ('+type(exc).__name__+'); inspect local inputs without printing credentials.\n')
    print(json.dumps({'python_files':len(report['python_files']),'replacements':len(report['replacements']),'environment_keys':len(report['environment_keys'])}))
if __name__=='__main__':main()
