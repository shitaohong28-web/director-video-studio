import json,os,subprocess,sys,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
import export_studio as export

class ExportPrivacy(unittest.TestCase):
    def test_only_explicit_files_are_exported(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);source=root/'source';source.mkdir()
            (source/'safe.py').write_text('print("generic")')
            (source/'personal.json').write_text('{"private":"do not include"}')
            with patch.multiple(export,ROOT=source,FILES=['safe.py'],DIRS=[]):
                value=export.export(root/'candidate')
            self.assertEqual([x['path'] for x in value['files']],['safe.py'])
            self.assertFalse((root/'candidate/personal.json').exists())

    def test_scanner_itself_has_no_credential_exemption(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'export_studio.py'
            path.write_text('key="'+'sk-'+'a'*40+'"')
            self.assertIn('credential',[x['kind'] for x in export.scan(tmp)])

    def test_scanner_detects_session_and_token_without_printing_secret(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'tool.py'
            session = '-'.join('1'*size for size in (8,4,4,4,12))
            token = 'github_pat_' + 'x'*42
            path.write_text(session + '\n' + token, encoding='utf-8')
            hits = export.scan(tmp)
            self.assertEqual({r['kind'] for r in hits}, {'session_id','access_token'})
            self.assertNotIn(session, str(hits))
            self.assertNotIn(token, str(hits))

    def test_verify_detects_content_drift_and_extra_allowed_type(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve()
            source=root/'source'
            source.mkdir()
            (source/'safe.py').write_text('print(1)')
            dest=root/'candidate'
            with patch.multiple(export,ROOT=source,FILES=['safe.py'],DIRS=[]):
                export.export(dest)
                self.assertFalse(export.verify(dest)['findings'])
                (dest/'safe.py').write_text('print(2)')
                self.assertEqual(export.verify(dest)['findings'][0]['kind'],'manifest_mismatch')
                (dest/'data.json').write_text('{}')
                self.assertEqual(export.verify(dest)['findings'][0]['kind'],'file_set_mismatch')

    def test_full_exported_candidate_passes_scan_and_imports_core_modules(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest=Path(tmp)/'public-candidate'
            manifest=export.export(dest)
            self.assertEqual(manifest['scan_findings'],[])
            self.assertEqual(manifest['status'],'SCAN_PASS_PENDING_RELEASE_REVIEW')
            self.assertTrue((dest/'tools/studio-ui/app.js').is_file())
            probe=(
                'import importlib,sys;'
                'mods=["director","reviewer","workflow_orchestrator","video_workflow",'
                '"chunk_cache","studio_workbench_export","studio_workbench_server",'
                '"pool_retime","evidence_review","topic_guard"];'
                '[importlib.import_module(m) for m in mods];'
                'print("IMPORT_ALL_OK")'
            )
            env=os.environ.copy()
            env['PYTHONDONTWRITEBYTECODE']='1'
            env['PYTHONPATH']=os.pathsep.join([
                str(dest/'tools'),
                str(dest/'modules/video-director-agent'),
                str(dest/'modules/video-reviewer-agent'),
                str(dest),
            ])
            proc=subprocess.run([sys.executable,'-B','-c',probe],cwd=str(dest),env=env,capture_output=True,text=True,check=True)
            self.assertIn('IMPORT_ALL_OK',proc.stdout)
            self.assertEqual(manifest['license_decision'],'NO_LICENSE_GRANTED')
            self.assertTrue((dest/'.gitignore').is_file())
            self.assertFalse((dest/'.codex/config.toml').exists())
            self.assertFalse((dest/'tools/release_reviewer_check.py').exists())
            self.assertNotIn('studio_bench.py',(dest/'tools/studio_local.py').read_text('utf-8'))
            self.assertIn('review-only-pilot',(dest/'modules/video-director-agent/director.py').read_text('utf-8'))
            smoke=subprocess.run([sys.executable,'-B','-S','tools/public_smoke.py'],
                                 cwd=dest,env=env,stdout=subprocess.PIPE,check=True,timeout=120)
            self.assertEqual(json.loads(smoke.stdout)['status'],'METADATA_SMOKE_PASS')

if __name__=='__main__':unittest.main()
