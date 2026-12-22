import configparser
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import stock_env as env

class EnvTests(unittest.TestCase):
    def setUp(self):
        env.reset_env_cache()
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.patch=patch.dict(os.environ,{},clear=True);self.patch.start()
        self.addCleanup(self.patch.stop);self.addCleanup(env.reset_env_cache)
        self.file=self.root/'.env';self.file.write_text('')
        os.environ['STOCK_ENV_FILE']=str(self.file)
    def test_roundtrip_special_characters(self):
        values={'PASSWORD':"fake$pa#ss'a\\b%word",'EMPTY':'','LITERAL':'$(touch /tmp/never-run) ${X}'}
        self.assertEqual(env.parse_env(env.dump_env(values)),values)
    def test_process_environment_including_empty_wins(self):
        self.file.write_text("PASSWORD='file-value'\nTOKEN='file-token'\n")
        os.environ['PASSWORD']='process-value';os.environ['TOKEN']=''
        self.assertEqual(env.required('PASSWORD'),'process-value')
        with self.assertRaises(RuntimeError):env.required('TOKEN')
    def test_malformed_messages_do_not_include_values(self):
        for text in ("KEY='fake-secret",'KEY=fake-secret\nKEY=second','not-a-key fake-secret','KEY=fake-secret\x00'):
            with self.assertRaises(ValueError) as ctx:env.parse_env(text)
            self.assertNotIn('fake-secret',str(ctx.exception))
    def test_missing_configuration_before_connection(self):
        with self.assertRaisesRegex(RuntimeError,'POSTGRES_PASSWORD'):env.postgres_kwargs()
    def test_driver_kwargs_keep_password_literal(self):
        value="fake' $pass#%\\test"
        settings={'POSTGRES_HOST':'127.0.0.1','POSTGRES_PORT':'5433','POSTGRES_DB':'test','POSTGRES_USER':'test','POSTGRES_PASSWORD':value}
        self.file.write_text(env.dump_env(settings))
        kwargs=env.postgres_kwargs();self.assertEqual(kwargs['password'],value);self.assertEqual(kwargs['port'],5433)
    def test_switch_env_file_preserves_process_override(self):
        self.file.write_text("ONE='first'\nTWO='file'\n");os.environ['TWO']='process'
        self.assertEqual(env.required('ONE'),'first')
        second=self.root/'second.env';second.write_text("ONE='second'\nTWO='other'\n")
        os.environ['STOCK_ENV_FILE']=str(second)
        self.assertEqual(env.required('ONE'),'second');self.assertEqual(env.required('TWO'),'process')
    def test_broker_percent_is_not_interpolated(self):
        for name,_,_ in env.BROKER_VARS:os.environ[name]='fake%value'
        config=env.broker_config(configparser.ConfigParser(interpolation=None))
        self.assertEqual(config.get('Api','Secret'),'fake%value')
    def test_cli_only_runs_synthetic_script_with_its_arguments(self):
        self.file.write_text("TOKEN='fake$literal#value'\n")
        script=self.root/'fake.py';script.write_text('import stock_env,sys,json\nprint(json.dumps([stock_env.required("TOKEN"),sys.argv[1:]]))\n')
        result=subprocess.run([sys.executable,str(Path(env.__file__)),'--env-file',str(self.file),'--run',str(script),'one'],text=True,capture_output=True,env=dict(os.environ))
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(json.loads(result.stdout),['fake$literal#value',['one']])
    def test_shell_expression_remains_literal(self):
        marker=self.root/'not-created';value='$(touch '+str(marker)+')'
        self.file.write_text(env.dump_env({'TOKEN':value}))
        self.assertEqual(env.required('TOKEN'),value);self.assertFalse(marker.exists())

if __name__=='__main__':unittest.main()
