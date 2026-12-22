import ast
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from migrate import Migration
from stock_env import parse_env

class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);self.source=self.root/'source';self.source.mkdir();self.output=self.root/'out'
    def write(self,name,text):
        path=self.source/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_text(text);return path
    def test_source_unchanged_and_no_data_copied(self):
        original='import psycopg2\npassword="synthetic-password"\nconn=psycopg2.connect("host=localhost password=synthetic-password")\n'
        self.write('app.py',original);self.write('raw.csv','must-not-copy');self.write('credentials.json','must-not-copy')
        Migration(self.source,self.output).run()
        self.assertEqual((self.source/'app.py').read_text(),original)
        self.assertFalse((self.output/'raw.csv').exists());self.assertFalse((self.output/'credentials.json').exists())
        self.assertEqual(stat.S_IMODE((self.output/'.env').stat().st_mode),0o600)
        for name in ('app.py','.env.example','migration-manifest.json'):
            self.assertNotIn('synthetic-password',(self.output/name).read_text())
        self.assertEqual(parse_env((self.output/'.env').read_text())['POSTGRES_PASSWORD'],'synthetic-password')
        self.assertIn('postgres_kwargs()', (self.output/'app.py').read_text())
    def test_existing_configuration_wins_over_hardcoded_default(self):
        self.write('.env',"DB_PASSWORD='synthetic$override#value'\nDB_HOST='127.0.0.1'\n")
        self.write('app.py','import os\nimport psycopg2\npassword=os.environ.get("POSTGRES_PASSWORD","old-fake-password")\n')
        Migration(self.source,self.output).run()
        values=parse_env((self.output/'.env').read_text())
        self.assertEqual(values['POSTGRES_PASSWORD'],'synthetic$override#value')
        self.assertNotIn('old-fake-password',(self.output/'app.py').read_text())
    def test_distinct_tokens_keep_distinct_values(self):
        self.write('a.py','token="fake-one"\n');self.write('b.py','token="fake-two"\n')
        Migration(self.source,self.output).run()
        values=parse_env((self.output/'.env').read_text())
        self.assertEqual(values['TOKEN'],'fake-one');self.assertEqual(values['TOKEN_2'],'fake-two')
        self.assertIn("required('TOKEN_2')",(self.output/'b.py').read_text())
    def test_positional_broker_and_notification_credentials(self):
        self.write('app.py','api.login("fake-account", "fake-password")\nWebhook.partial(12345,"fake-webhook-token")\nNotifyList=["fake-list-one","fake-list-two"]\nheaders={"Authorization":"Bearer fake-bearer-token"}\n')
        Migration(self.source,self.output).run();text=(self.output/'app.py').read_text()
        for value in ('fake-account','fake-password','fake-webhook-token','fake-list-one','fake-list-two','fake-bearer-token'):self.assertNotIn(value,text)
        ast.parse(text)
    def test_existing_destination_is_never_overwritten(self):
        self.output.mkdir(); marker=self.output/'marker';marker.write_text('keep')
        with self.assertRaises(ValueError):Migration(self.source,self.output).run()
        self.assertEqual(marker.read_text(),'keep')
    def test_future_import_and_unicode_offsets(self):
        self.write('app.py','#!/usr/bin/env python3\n"""說明"""\nfrom __future__ import annotations\n說明="字"; token="fake-中文-secret"\n')
        Migration(self.source,self.output).run();text=(self.output/'app.py').read_text()
        compile(text,'migrated','exec');self.assertIn('說明="字"',text);self.assertNotIn('fake-中文-secret',text)
    def test_credential_comments_are_removed(self):
        self.write('app.py','# password="fake-historical-value"\nx=1 # token="fake-comment-value"\n')
        Migration(self.source,self.output).run();text=(self.output/'app.py').read_text()
        self.assertNotIn('fake-',text);ast.parse(text)
    def test_broker_ini_is_not_copied(self):
        self.write('compose/finlab/notebooks/config.ini','[Core]\nEntry=test\n[Cert]\nPath=test.p12\n[Api]\nKey=fake-key\nSecret=fake%secret\n[User]\nAccount=fake-account\n')
        self.write('app.py','config.read("config.ini")\n')
        Migration(self.source,self.output).run()
        self.assertFalse((self.output/'compose/finlab/notebooks/config.ini').exists())
        self.assertIn('broker_config(config)',(self.output/'app.py').read_text())
        self.assertEqual(parse_env((self.output/'.env').read_text())['BROKER_API_SECRET'],'fake%secret')
    def test_missing_port_fails_before_legacy_retry_or_driver_import(self):
        self.write('app.py','import psycopg2\npassword="fake-password"\nwhile True:\n    try:\n        conn=psycopg2.connect("unused")\n    except:\n        pass\n')
        Migration(self.source,self.output).run()
        environment={'PATH':os.environ.get('PATH',''),'POSTGRES_PORT':''}
        result=subprocess.run([sys.executable,str(self.output/'stock_env.py'),'--run',str(self.output/'app.py')],env=environment,capture_output=True,text=True,timeout=5)
        self.assertNotEqual(result.returncode,0)
        self.assertIn('POSTGRES_PORT',result.stderr)
        self.assertNotIn('fake-password',result.stderr)
        self.assertNotIn('ModuleNotFoundError',result.stderr)

if __name__=='__main__':unittest.main()
