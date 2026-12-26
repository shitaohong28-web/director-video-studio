"""Bounded, once-only dialogue adjustment. No real audio or user evidence."""
from pathlib import Path
import sys
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parent))
import dialogue_master as dm


class SecondaryLevel(unittest.TestCase):
    def setUp(self):
        self.n = 48000
        self.m = dict(input_i=-25.4,input_tp=-.8)
        self.base = dict(dm.recipe(-25.4, -.8, self.n, allow_limiter=True),
                         resampling="none",measured=self.m)
        self.before = dict(input_i=-16.2,input_tp=-3.6,aac_sha256="a"*64,
                           binding_sha256="b"*64,receipt_sha256="c"*64)

    def test_single_compensation_does_not_move_or_resample(self):
        fixed = dm.correction(self.base,self.n,self.before)
        self.assertEqual(fixed["post_gain_db"],1)
        self.assertEqual(fixed["gain_db"],self.base["gain_db"])
        self.assertEqual(fixed["filter"],self.base["filter"].replace("[outa]",",volume=1dB:precision=double[outa]"))
        self.assertTrue(dm.verifies_limiter(fixed,self.n))
        self.assertFalse(dm.verifies_limiter(fixed,self.n+1))
        with self.assertRaises(ValueError):
            dm.correction(fixed,self.n,self.before)

    def test_outside_bounded_retry_is_never_eligible(self):
        for changes in (dict(input_i=-16),dict(input_i=-16.8),dict(input_i=-14),
                        dict(input_tp=-2.9),dict(input_tp=float("nan")),dict(input_i=float("inf")),
                        dict(input_tp="-3.6"),dict(aac_sha256="bad"),dict(binding_sha256=True)):
            with self.subTest(keys=list(changes)),self.assertRaises(ValueError):
                dm.correction(self.base,self.n,{**self.before,**changes})
        for key,value in (("resampling","other"),("version",dm.GAIN),("gain_db",20)):
            with self.subTest(key=key),self.assertRaises(ValueError):
                dm.correction({**self.base,key:value},self.n,self.before)

    def test_processing_evidence_is_part_of_the_accepted_recipe(self):
        self.assertFalse(dm.verifies_limiter(dict(self.base,post_gain_db=1),self.n))
        fixed = dm.correction(self.base,self.n,self.before)
        for field,value in (("post_gain_db",2), ("version",dm.LIMITED),("retry_probe",None),
                ("retry_probe",dict(self.before,input_tp=-1)),("filter",self.base["filter"])):
            with self.subTest(field=field):
                self.assertFalse(dm.verifies_limiter({**fixed,field:value},self.n))

    def test_retry_uses_original_parent_and_second_encode_also_has_to_pass(self):
        import t05_audio_contract as audio
        from unittest.mock import patch
        tools=dict(contract_code="current")
        base = dict(self.base,tools=tools,program=dict(start_sample=0,end_sample=self.n))
        def run(first,second):
            calls=[]
            def attempt(project,parent,binding,publication,create,timeout):
                calls.append((parent,binding["version"],create))
                return "slot",dict(aac_sha256="a"*64),binding,(first if len(calls)==1 else second)
            with patch.object(audio,"_master_attempt",side_effect=attempt),patch.object(audio,"_tool_key",return_value=tools):
                result=audio._normalized_result(None,"parent",base,None,True,None)
            return calls,result
        okay=dict(input_i=-15.6,input_tp=-2.1)
        first=dict(input_i=-16.3,input_tp=-3.6)
        self.assertEqual(run(okay,first)[0],[("parent",dm.LIMITED,True)])
        calls,result=run(first,okay)
        self.assertEqual(calls,[("parent",dm.LIMITED,True),("parent",dm.CORRECTED,True)])
        self.assertEqual(result[2]["retry_probe"]["input_i"],-16.3)
        for fail in (first,dict(input_i=-15.6,input_tp=-.95),dict(input_i=-11.9,input_tp=-3)):
            with self.subTest(result=fail),self.assertRaisesRegex(RuntimeError,"loudness or true peak"):
                run(first,fail)

    def test_constant_gain_input_is_never_automatically_corrected(self):
        import t05_audio_contract as audio
        from unittest.mock import patch
        with patch.object(audio,"_master_attempt",return_value=(None,{},dict(version=dm.GAIN),
                dict(input_i=-16.3,input_tp=-3.6))) as call:
            with self.assertRaisesRegex(RuntimeError,"loudness or true peak"):
                audio._normalized_result(None,"parent",None,None,False,None)
            self.assertEqual(call.call_count,1)

    def test_retry_snapshot_rejects_changes_to_the_first_encoding_and_pcm(self):
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        import t05_audio_contract as audio
        import json
        import hashlib
        with TemporaryDirectory() as td:
            project = Path(td)
            first = dict(self.base,parent={"id":"same"},source_sha256="e"*64,
                         program={"start_sample":0,"end_sample":self.n})
            key = audio.cache.digest_json(first)
            output = project/"cache/audio"/("MASTER-"+key+".m4a")
            output.parent.mkdir(parents=True)
            pcm,_ = audio._paths(output,"0"*32)
            output.write_bytes(b"dummy")
            pcm.write_bytes(b"pcm")
            h=lambda p:hashlib.sha256(p.read_bytes()).hexdigest()
            rec=dict(aac_sha256=h(output),pcm_sha256=h(pcm),status="PASS",attempt="0"*32,binding_sha256=key)
            txn=dict(binding=first,receipt=rec,attempt="0"*32,version=audio.VERSION,
                     aac_sha256=h(output),pcm_sha256=h(pcm))
            side=audio.receipt_path(output)
            side.write_text(json.dumps(txn),"utf8")
            proof=dict(self.before,binding_sha256=key,receipt_sha256=audio.cache.digest_json(rec),aac_sha256=h(output))
            adjusted=dm.correction(first,self.n,proof)
            with patch.object(audio.cache,"require_cache_targets"),patch.object(audio,"_require_execution"):
                audio._verify_retry_snapshot(project, adjusted)
                for path in (pcm,output,side):
                    with self.subTest(item=path.name):
                        data=path.read_bytes()
                        path.write_bytes(data+b"x")
                        with self.assertRaises((RuntimeError,ValueError)):
                            audio._verify_retry_snapshot(project,adjusted)
                        path.write_bytes(data)
