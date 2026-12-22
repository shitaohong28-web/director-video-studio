"""Privacy, inheritance and fail-closed regression tests using synthetic users."""
import copy, hashlib, json, os, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
import studio_profiles as p

class Profiles(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.env=patch.dict(os.environ,{'VIDEO_DIRECTOR_HOME':str(self.root/'private')})
        self.env.start();self.addCleanup(self.env.stop)
        self.example=copy.deepcopy(p.read(p.ROOT/'profiles/default.json'))
        self.example.update(profile_id='test-user',version='1')

    def write(self,name,value):
        path=self.root/name;p.atomic(path,value);return path

    def test_clean_user_has_no_private_fallback(self):
        self.assertEqual(p.context()['profile_id'],'default')
        self.assertFalse(p.home().exists())
        self.assertEqual(p.context()['loaded_rules'],[])

    def test_selected_missing_or_corrupt_is_error(self):
        p.atomic(p.home()/'settings.json',{'schema_version':1,'active_profile':'missing'})
        with self.assertRaises(FileNotFoundError):p.context()
        p.atomic(p.home()/'profiles/missing.json',{'broken':True})
        with self.assertRaises(ValueError):p.context()

    def test_git_checkout_and_worktree_private_home_rejected(self):
        checkout=self.root/'checkout';checkout.mkdir();(checkout/'.git').write_text('gitdir: somewhere')
        with patch.dict(os.environ,{'VIDEO_DIRECTOR_HOME':str(checkout/'private')}):
            with self.assertRaisesRegex(ValueError,'INSIDE_GIT'):p.home()

    def test_safety_keys_and_unknown_versions_rejected(self):
        for key in ('core','final_approval','independent_reviewer','extra'):
            value=copy.deepcopy(self.example);value[key]=False
            with self.assertRaises(ValueError):p.validate(value)
        value=copy.deepcopy(self.example);value['preferences']['max_revision_rounds']=3
        with self.assertRaises(ValueError):p.validate(value)
        value=copy.deepcopy(self.example);value['schema_version']=99
        with self.assertRaises(ValueError):p.validate(value)

    def test_inheritance_task_user_project_default(self):
        user=copy.deepcopy(self.example);user['preferences']={'music':'user'}
        p.install(self.write('user.json',user),True)
        project=copy.deepcopy(self.example);project['preferences']={'music':'project','visual_style':'project'}
        project_path=self.write('project.json',project)
        self.assertEqual(p.resolve(project_path)['preferences']['music'],'user')
        task=copy.deepcopy(self.example);task['preferences']={'music':'task'}
        resolved=p.resolve(project_path,task)
        self.assertEqual(resolved['preferences']['music'],'task')
        self.assertEqual(resolved['preferences']['visual_style'],'project')
        self.assertEqual(resolved['core'],p.CORE)

    def test_lazy_role_mode_hash_and_path_boundary(self):
        text='Synthetic test preference only.';body=text.encode()
        rule=p.home()/'rules/test.txt';rule.parent.mkdir(parents=True);rule.write_bytes(body)
        entry={'id':'test-rule','path':'rules/test.txt','sha256':hashlib.sha256(body).hexdigest(),'domain':'test','modes':['documentary'],'roles':['reviewer'],'phases':['review']}
        self.example['rule_index']=[entry];p.install(self.write('user.json',self.example),True)
        self.assertEqual(p.context(mode='documentary',role='reviewer')['loaded_rules'],[])
        self.assertEqual(p.context(mode='commercial',role='reviewer',phase='review')['loaded_rules'],[])
        self.assertEqual(p.context(mode='documentary',role='director',phase='edit')['loaded_rules'],[])
        self.assertEqual(p.context(mode='documentary',role='reviewer',phase='review')['loaded_rules'][0]['text'],text)
        rule.write_text('tampered')
        with self.assertRaisesRegex(ValueError,'HASH_MISMATCH'):p.context(mode='documentary',role='reviewer',phase='review')
        with self.assertRaisesRegex(ValueError,'ESCAPE'):p.confined(p.home(),'../other')

    def test_project_rules_are_loaded_and_user_rule_id_takes_precedence(self):
        def entry(rule_id, filename, text):
            target=p.home()/'rules'/filename;target.parent.mkdir(parents=True,exist_ok=True)
            target.write_bytes(text.encode())
            return {'id':rule_id,'path':'rules/'+filename,'sha256':hashlib.sha256(text.encode()).hexdigest(),
                    'domain':'visual','modes':['commercial'],'roles':['director'],'phases':['edit']}
        user=copy.deepcopy(self.example)
        user['rule_index']=[entry('shared','user.txt','User framing preference.')]
        p.install(self.write('user.json',user),True)
        project=copy.deepcopy(self.example)
        project['rule_index']=[entry('shared','project.txt','Lower-priority project framing.'),
                               entry('project-only','color.txt','Project palette preference.')]
        project_path=self.write('project.json',project)
        context=p.context(mode='commercial',phase='edit',project=project_path)
        self.assertEqual([r['text'] for r in context['loaded_rules']],
                         ['User framing preference.','Project palette preference.'])
        self.assertEqual(p.context(mode='commercial',project=project_path)['loaded_rules'],[])
        self.assertEqual(p.context(mode='commercial',role='reviewer',phase='review',project=project_path)['loaded_rules'],[])
        (p.home()/'rules/color.txt').write_text('changed')
        with self.assertRaisesRegex(ValueError,'HASH_MISMATCH'):
            p.context(mode='commercial',phase='edit',project=project_path)

    def test_project_rule_index_exposes_ids_for_targeted_loading(self):
        project=copy.deepcopy(self.example)
        project['rule_index']=[{'id':'project-only','path':'rules/project.txt','sha256':'a'*64,
                               'domain':'visual','modes':['commercial'],'roles':['director'],'phases':['edit']}]
        project_path=self.write('project.json',project)
        page=p.rule_index('commercial','director',project=project_path)
        self.assertEqual([r['id'] for r in page['rules']],['project-only'])

    def test_install_revision_migration_rollback(self):
        source=self.write('source.json',self.example);p.install(source,True)
        old=copy.deepcopy(self.example);self.example['version']='2';p.install(self.write('new.json',self.example))
        revision=next((p.home()/'profiles/revisions').glob('*.json'))
        p.install(revision)
        self.assertEqual(p.read(p.profile_path('test-user')),old)
        old['schema_version']=1;src=self.write('v1.json',old);p.migrate(src,self.root/'v2.json')
        self.assertEqual(p.read(src)['schema_version'],1)
        self.assertEqual(p.read(self.root/'v2.json')['schema_version'],2)

    def test_frozen_job_receipt_cannot_change(self):
        job=self.root/'job';p.atomic(job/'job_manifest.json',{'state':'FINALIZED'})
        with self.assertRaisesRegex(ValueError,'READ_ONLY'):p.record(job)
        self.assertFalse((job/'profile-contexts').exists())
        p.atomic(job/'job_manifest.json',{'state':'WAITING_HUMAN_REVIEW'})
        p.atomic(job/'STATE.json',{'final_master_frozen':True})
        with self.assertRaisesRegex(ValueError,'READ_ONLY'):p.record(job)
        self.assertFalse((job/'profile-contexts').exists())

    def test_new_review_profile_binding_expires_when_preferences_change(self):
        import workflow_orchestrator as workflow
        source=self.write('user.json',self.example);p.install(source,True)
        binding=p.context(mode='documentary',role='reviewer',phase='review')['context_sha256']
        state={'rounds':[{}],'review_type':'DOCUMENTARY_REVIEW','profile_binding':binding}
        workflow.review_dependencies(state)
        changed=copy.deepcopy(self.example);changed['preferences']['music']='changed preference'
        p.install(self.write('changed.json',changed))
        with self.assertRaisesRegex(ValueError,'REVIEW_PROFILE_CHANGED'):workflow.review_dependencies(state)

    def test_rule_index_is_bounded_and_domain_filtered(self):
        rows=[{'id':str(i),'modes':['documentary'],'roles':['director'],'domain':'visual' if i%2 else 'story'} for i in range(100)]
        with patch.object(p,'resolve',return_value={'rule_index':rows}):
            value=p.rule_index('documentary','director','visual',limit=20)
            self.assertEqual(value['total'],50);self.assertEqual(len(value['rules']),20)
            self.assertEqual(value['next_offset'],20)
            with self.assertRaises(ValueError):p.rule_index(limit=100)

    def test_reviewer_focus_reaches_actual_native_dispatch_prompt(self):
        import sys
        sys.path[:0]=[str(p.ROOT/'modules/video-reviewer-agent'),str(p.ROOT/'modules/video-director-agent')]
        import reviewer
        value=copy.deepcopy(self.example);value['preferences']['reviewer_focus']=['SYNTHETIC_CURRENT_USER_FOCUS']
        value['preferences'].update(story_structure='SYNTHETIC_STORY_STRUCTURE',
                                    visual_style='SYNTHETIC_VISUAL_STYLE',subtitle_style='SYNTHETIC_SUBTITLE_STYLE',
                                    music='SYNTHETIC_MUSIC_STYLE',provider='IRRELEVANT_PROVIDER_SETTING')
        p.install(self.write('user.json',value),True)
        folder=self.root/'workflow';p.atomic(folder/'workflow.json',{'review_type':'DOCUMENTARY_REVIEW'})
        p.atomic(folder/'round-00/evidence/package.json',{'identity':{'media_sha256':'a'*64}})
        with patch.object(reviewer,'initial_prompt',return_value='No media processing in this metadata test.'):
            task=reviewer.native_task(folder,{'media_sha256':'a'*64},folder/'round-00',None)
        self.assertIn('SYNTHETIC_CURRENT_USER_FOCUS',task['prompt'])
        for marker in ('SYNTHETIC_STORY_STRUCTURE','SYNTHETIC_VISUAL_STYLE','SYNTHETIC_SUBTITLE_STYLE','SYNTHETIC_MUSIC_STYLE'):
            self.assertIn(marker,task['prompt'])
        self.assertNotIn('IRRELEVANT_PROVIDER_SETTING',task['prompt'])

if __name__=='__main__':unittest.main()
