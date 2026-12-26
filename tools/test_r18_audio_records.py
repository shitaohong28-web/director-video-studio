"""G5 audio evidence regressions. Synthetic JSON and mock interfaces only."""
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
for folder in ('tools', 'modules/video-reviewer-agent', 'modules/video-director-agent'):
    sys.path.insert(0, str(ROOT / folder))

import local_audio as la
import reviewer
import text_packet as packet
from media import digest, read, sha, write


CANDIDATE, OTHER, WAVE = 'a' * 64, 'b' * 64, 'c' * 64


def pcm(frames=8000):
    return dict(channels=1, sample_width_bytes=2, sample_rate_hz=16000,
                frame_count=frames, wav_sha256=WAVE)


def record(root, clock='output', media=CANDIDATE):
    identity = dict(input_sha256=media, model_sha256='d'*64, whisper_sha256='e'*64,
                    start=1., end=2., input_clock=clock, threads=2, no_initial_prompt=True)
    rows = [dict(input_start=1., input_end=1.6, text='fixture', tokens=[])]
    return dict(key=digest(identity), identity=identity, clock=clock, rows=rows,
                actual_audio_range=[1., 1.5], pcm_measurement=pcm(), continuous_hearing=False,
                artifact_hashes={str(root/'audio.wav'): WAVE, str(root/'timed_text.json'): 'f'*64})


class AudioPacketTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.package = self.root/'package.json'
        self.audio = self.root/'records.json'
        self.target = self.root/'packets'
        self.data = dict(identity=dict(media_sha256=CANDIDATE), duration=2., chapters=[],
                         local_audio_records=str(self.audio), artifact_hashes={})
        for name, values in (('subtitles.json', []), ('mapping.json', {'segments': []})):
            write(self.root/name, values)
            self.data['artifact_hashes'][str(self.root/name)] = sha(self.root/name)
        self.row = record(self.root)
        self.seal([self.row])

    def seal(self, rows):
        write(self.audio, rows)
        self.data['artifact_hashes'][str(self.audio)] = sha(self.audio)
        write(self.package, self.data)

    def export(self, phase='independent'):
        return read(packet.export(self.package, self.target, audio=self.audio, phase=phase))

    @staticmethod
    def local_clock():
        evidence = dict(method="registered local file SHA256 equality",
                        location="qa/automated.json", sha256=OTHER,
                        verified_scope="identical file coordinates only, no remote clock or perception")
        return dict(status="COMPLETE", candidate_sha256=CANDIDATE,
                    artifact_sha256=dict(segment_qa=OTHER, source_manifest=WAVE),
                    segment_content_sync=dict(gate="PASS", qa_sha256=OTHER),
                    time_mapping=dict(edges=dict(POOL=[
                        dict(evidence_scope="raw_to_pool", evidence=dict(evidence),
                             output=dict(stream=kind), status="EVIDENCE_REFERENCED")
                        for kind in ("video", "audio")])))

    def export_clock(self, clock):
        import chunk_cache
        job = self.root/"job"
        (job/chunk_cache.MANIFEST_REL).parent.mkdir(parents=True, exist_ok=True)
        write(job/chunk_cache.MANIFEST_REL, {})
        self.data["director_job"] = str(job)
        self.seal([self.row])
        with patch("sync_inventory.read_sync_inventory", return_value=clock), \
                patch("t19_content_sync.reviewer_projection", return_value=None):
            return self.export()

    def test_blind_review_keeps_both_clock_proofs_without_director_file(self):
        clock = self.local_clock()
        with self.assertRaisesRegex(ValueError, "later-phase path"):
            packet.validate_initial_fields(clock)
        actual = self.export_clock(clock)
        self.assertEqual(self.export_clock(clock), actual)
        for edge in actual["sync_inventory"]["time_mapping"]["edges"]["POOL"]:
            self.assertEqual(edge["evidence"]["location"], "artifact_sha256.segment_qa")
            self.assertEqual(edge["evidence"]["sha256"], OTHER)
        self.assertNotIn("qa/automated.json", json.dumps(actual))
        self.assertEqual(clock, self.local_clock())

    def test_blind_projection_rejects_stale_or_unrelated_private_references(self):
        for key, value in (("sha256", WAVE), ("method", "arbitrary"),
                           ("location", "private/knowledge/notes.json"),
                           ("location", "MASTER_EDIT_PLAN.json")):
            clock = self.local_clock()
            clock["time_mapping"]["edges"]["POOL"][0]["evidence"][key] = value
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                self.export_clock(clock)
        for key in ("source_manifest", "segment_qa"):
            clock = self.local_clock()
            del clock["artifact_sha256"][key]
            with self.subTest(missing=key), self.assertRaises(ValueError):
                self.export_clock(clock)
        self.assertFalse((self.target/'independent.text.json').exists())

    def test_other_candidate_cannot_be_sealed_or_exported(self):
        self.seal([self.row, record(self.root, media=OTHER)])
        with self.assertRaises(ValueError):
            self.export()
        self.assertFalse((self.target/'independent.text.json').exists())

    def test_input_clock_cannot_be_relabelled_as_output(self):
        original = record(self.root, clock='source')
        original['clock'] = 'output'
        self.seal([original])
        with self.assertRaises(ValueError):
            self.export()

    def test_unsealed_replacement_even_when_candidate_matches(self):
        self.row['rows'][0]['text'] = 'changed'
        write(self.audio, [self.row])
        with self.assertRaises(ValueError):
            self.export()

    def test_source_without_binding_never_reaches_source_check(self):
        self.seal([record(self.root, 'source', OTHER)])
        with self.assertRaises(ValueError):
            self.export('source_check')

    def test_false_pcm_end_is_rejected(self):
        self.row['actual_audio_range'][1] = 2.
        self.seal([self.row])
        with self.assertRaises(ValueError):
            self.export()

    def test_invalid_enrichment_stops_before_perception(self):
        write(self.audio, [record(self.root, media=OTHER)])
        self.data.pop('local_audio_records')
        self.data['artifact_hashes'].pop(str(self.audio))
        write(self.package, self.data)
        perception = self.root/'perception'
        write(perception/'perception.json', dict(media_sha256=CANDIDATE, artifact_hashes={}))
        with patch('media_policy.require_isolated', return_value={'fixture': True}):
            with self.assertRaises(ValueError):
                reviewer.enhance_package.__wrapped__(self.package, self.root/'enhanced', self.root,
                                                      perception_path=perception, audio_records=self.audio)
        self.assertFalse((self.root/'enhanced/package.json').exists())


    def test_blind_only_output_excerpts_intersecting_real_pcm(self):
        original = record(self.root, 'source', OTHER)
        original['rows'][0]['text'] = 'hidden source'
        self.row['rows'] += [dict(input_start=.2, input_end=.9, text='earlier'),
                             dict(input_start=1.5, input_end=1.8, text='later'),
                             dict(input_start=.9, input_end=1.15, text='left')]
        self.seal([original, self.row])
        with patch.object(packet, '_source_audio_binding', side_effect=AssertionError('source opened')), \
                patch.object(la, '_measure_pcm', side_effect=AssertionError('media opened')):
            result = self.export()
        text = json.dumps(result)
        for secret in ('hidden source', OTHER, 'earlier', 'later', '.wav', 'timed_text.json', 'tokens'):
            self.assertNotIn(secret, text)
        item, = result['local_audio_text']
        self.assertEqual(item['pcm_measurement_status'], 'MEASURED')
        self.assertEqual([(r['start'], r['end']) for r in item['text_segments']], [(1., 1.5), (1., 1.15)])
        self.assertTrue(all(r['timestamp_clamped_to_real_pcm'] for r in item['text_segments']))

    def test_same_read_covers_projection_and_hash(self):
        original = Path.read_bytes
        before = sha(self.audio)
        reads = []
        def swap(path):
            raw = original(path)
            if path == self.audio:
                reads.append(True)
                write(path, [record(self.root, media=OTHER)])
            return raw
        with patch.object(Path, 'read_bytes', swap):
            result = self.export()
        self.assertEqual(reads, [True])
        self.assertEqual(result['provenance']['local_audio_records_sha256'], before)
        self.assertEqual(result['local_audio_text'][0]['input_sha256'], CANDIDATE)
        with self.assertRaises(ValueError):
            packet.export(self.package, self.target)  # Omitting the argument cannot skip the package seal.

    def test_unregistered_path_and_hash_rejected(self):
        alternate = self.root/'other.json'
        write(alternate, [self.row])
        self.data['artifact_hashes'][str(alternate)] = sha(alternate)
        write(self.package, self.data)
        with self.assertRaises(ValueError):
            packet.export(self.package, self.target, audio=alternate)
        self.data['artifact_hashes'].pop(str(self.audio))
        write(self.package, self.data)
        with self.assertRaises(ValueError):
            self.export()

    def test_invalid_metadata_and_malformed_rows_fail_closed(self):
        for section, field, value in (
                ('identity', 'input_sha256', 'x'*64), ('identity', 'no_initial_prompt', 1),
                ('identity', 'start', True), ('identity', 'end', float('inf')),
                ('identity', 'end', 122.), ('record', 'actual_audio_range', [True, 1.5]),
                ('record', 'actual_audio_range', [1., float('nan')]),
                ('record', 'actual_audio_range', [1., .9]), ('record', 'actual_audio_range', [.9, 1.5]),
                ('record', 'artifact_hashes', {}), ('record', 'pcm_measurement', None),
                ('pcm_measurement', 'frame_count', True), ('pcm_measurement', 'frame_count', 0),
                ('pcm_measurement', 'sample_width_bytes', 1), ('pcm_measurement', 'channels', 2),
                ('pcm_measurement', 'sample_rate_hz', 8000), ('pcm_measurement', 'wav_sha256', OTHER),
                ('row', 'input_start', 1.7), ('row', 'input_end', float('nan')),
                ('row', 'text', 'data:audio/wav;base64,AAAA'), ('row', 'text', 'X:' + r'\fixture\audio.wav')):
            with self.subTest(section=section, field=field, value=value):
                item = record(self.root)
                target = item if section == 'record' else item['rows'][0] if section == 'row' else item[section]
                target[field] = value
                item['key'] = digest(item['identity'])
                self.seal([item])
                with self.assertRaises(ValueError):
                    self.export()
        self.data['duration'] = 1.4
        self.seal([self.row])
        with self.assertRaises(ValueError):
            self.export()

    def test_source_check_uses_registered_master_duration_and_identity(self):
        import video_workflow as workflow
        job = self.root/'job'
        self.data['director_job'] = str(job)
        source = dict(status='READY', sha256=OTHER, media_path=str(job/'synthetic-input'),
                      source_url='local://sha256/'+OTHER, probe=dict(duration=9., audio_duration=8.),
                      rights=dict(editable=True, basis='fixture', scope='isolated_test'),
                      timebase=dict(kind='local_master', verified=True, evidence='fixture'))
        plan = dict(source_hash=OTHER, source=source['media_path'], segments=[])
        write(job/'source_manifest.json', source)
        write(job/workflow.PLAN_NAME, plan)
        self.data['identity']['plan_sha256'] = sha(job/workflow.PLAN_NAME)
        manifest = dict(identity=dict(platform='local_test', sha256=OTHER), source_url=source['source_url'],
                        review=dict(sha256=CANDIDATE, plan_hash=workflow.sha256_json(plan)))
        write(job/'job_manifest.json', manifest)
        original = record(self.root, 'source', OTHER)
        original['identity'].update(start=3., end=4.)
        original['key'] = digest(original['identity'])
        original['actual_audio_range'] = [3., 3.5]
        original['rows'][0].update(input_start=3., input_end=3.5)
        self.seal([original])
        item, = self.export('source_check')['local_audio_text']
        self.assertEqual(item['actual_audio_range'], [3., 3.5])
        self.assertEqual(item['input_sha256'], OTHER)
        for change in (dict(sha256=CANDIDATE), dict(rights={}), dict(probe=dict(audio_duration=3.1)),
                       dict(status='BLOCKED'), dict(timebase={}), dict(media_path='unrelated')):
            write(job/'source_manifest.json', dict(source, **change))
            with self.subTest(field=next(iter(change))), self.assertRaises(ValueError):
                packet.local_audio_snapshot(self.data, self.audio, 'source_check')
        write(job/'source_manifest.json', source)
        manifest['review']['sha256'] = OTHER
        write(job/'job_manifest.json', manifest)
        with self.assertRaises(ValueError):
            packet.local_audio_snapshot(self.data, self.audio, 'source_check')

    def test_legacy_is_unmeasured_and_cannot_enrich_a_new_package(self):
        self.row.pop('pcm_measurement')
        self.row['actual_audio_range'] = [1., 2.]
        self.seal([self.row])
        item, = self.export()['local_audio_text']
        self.assertEqual(item['pcm_measurement_status'], 'UNVERIFIED_LEGACY_RANGE')
        self.assertNotIn('timestamp_clamped_to_real_pcm', item['text_segments'][0])
        with self.assertRaises(ValueError):
            packet.local_audio_snapshot(self.data, self.audio, 'source_check', adding=True)

    def test_previously_dispatched_legacy_packet_keeps_original_bytes(self):
        self.target = self.root/'round-00/evidence/text-packets'
        self.row.pop('pcm_measurement')
        self.row['actual_audio_range'] = [1., 2.]
        self.seal([self.row])
        old = self.export()
        old['provenance'].pop('local_audio_records_sha256')
        item, = old['local_audio_text']
        item.pop('pcm_measurement_status')
        segment, = item['text_segments']
        segment['timestamp_clamped_to_real_pcm'] = segment.pop('timestamp_clamped_to_declared_range')
        path = self.target/'independent.text.json'
        write(path, old)
        registered = dict(owner='video_reviewer', phase='independent',
                          inputs=[dict(path=str(path), sha256=sha(path))])
        write(self.root/'workflow.json', dict(coordination=dict(dispatches={'fixture': dict(task=registered)})))
        before = path.read_bytes()
        self.assertEqual(self.export(), old)
        self.assertEqual(path.read_bytes(), before)
        path.write_bytes(before + b' ')
        with self.assertRaises(ValueError):
            self.export()

    def test_enhancement_verifies_files_and_reuses_only_the_bound_snapshot(self):
        self.data.pop('local_audio_records')
        self.data['artifact_hashes'].pop(str(self.audio))
        write(self.package, self.data)
        perception = self.root/'perception'
        write(perception/'perception.json', dict(media_sha256=CANDIDATE, artifact_hashes={}))
        timed = self.root/'timed_text.json'
        write(timed, self.row['rows'])
        self.row['artifact_hashes'][str(timed)] = sha(timed)
        write(self.audio, [self.row])
        write(self.root/'receipt.json', self.row)
        def enhance():
            return reviewer.enhance_package.__wrapped__(self.package, self.root/'enhanced', self.root,
                                                        perception_path=perception, audio_records=self.audio)
        with patch('media_policy.require_isolated', return_value={'fixture': True}), \
                patch.object(la, 'require_isolated', return_value={'fixture': True}), \
                patch.object(la, '_measure_pcm', return_value=pcm()) as measure:
            write(timed, [])
            with self.assertRaises(ValueError):
                enhance()
            write(timed, self.row['rows'])
            enhanced = enhance()
            package = read(enhanced)
            self.assertEqual(package['artifact_hashes'][str(self.audio)], sha(self.audio))
            measure.reset_mock()
            self.assertEqual(enhance(), enhanced)
            measure.assert_not_called()
            write(self.audio, [])
            with self.assertRaises(ValueError):
                enhance()


class TranscribeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.out = self.root/'out'
        self.inputs = self.root/'inputs'
        self.args = (self.inputs/'synthetic', 1., 2., self.out, self.inputs/'cli', self.inputs/'model')
        write(self.out/'asr.json', {'transcription': []})
        for target, kwargs in (
                ('local_audio.require_isolated', dict(return_value={'fixture': True})),
                ('local_audio.local_file', dict(side_effect=Path)),
                ('local_audio.offline_environment', dict(return_value={})),
                ('local_audio.token_network_policy', dict(return_value=dict(
                    is_appcontainer=True, standard_network_capabilities=[]))),
                ('whisper_paths.workspace', dict(return_value=self.out)),
                ('whisper_paths.copy_results', {})):
            self.enterContext(patch(target, **kwargs))
        def fixture_hash(p):
            return {'synthetic': CANDIDATE, 'cli': 'e'*64, 'model': 'd'*64,
                    'audio.wav': WAVE}.get(Path(p).name) or sha(p)
        self.enterContext(patch.object(la, 'sha', side_effect=fixture_hash))
        self.measure = self.enterContext(patch.object(la, '_measure_pcm', create=True, return_value=pcm()))
        self.spawn = self.enterContext(patch.object(la.subprocess, 'Popen'))
        self.spawn.return_value.poll.return_value = 0
        self.spawn.return_value.returncode = 0

    def test_short_tail_uses_actual_frames(self):
        result = la.transcribe.__wrapped__(*self.args)
        self.assertEqual(result['actual_audio_range'], [1., 1.5])
        self.assertEqual(result['identity']['end'], 2.)
        self.assertEqual(result['pcm_measurement'], pcm())
        self.assertEqual(self.spawn.call_count, 2)


    def test_verified_cache_hit_and_migration_do_not_retranscribe_or_rewrite(self):
        result = la.transcribe.__wrapped__(*self.args)
        receipt = self.out/'receipt.json'
        before = receipt.read_bytes()
        self.spawn.reset_mock()
        self.assertEqual(la.transcribe.__wrapped__(*self.args), result)
        self.assertEqual(receipt.read_bytes(), before)
        legacy = dict(result, actual_audio_range=[1., 2.])
        legacy.pop('pcm_measurement')
        write(receipt, legacy)
        before = receipt.read_bytes()
        self.assertEqual(la.transcribe.__wrapped__(*self.args), result)
        self.assertEqual(receipt.read_bytes(), before)
        write(self.out/'timed_text.json', [{'text': 'changed'}])
        with self.assertRaises(ValueError):
            la.transcribe.__wrapped__(*self.args)
        self.spawn.assert_not_called()

    def test_derivatives_must_match_original_clock_and_input_receipt(self):
        result = la.transcribe.__wrapped__(*self.args)
        self.assertEqual(la.verify_audio_files(result), pcm())
        for change in (dict(input_sha256=OTHER), dict(input_clock='source'), dict(start=0.5),
                       dict(model_sha256=OTHER), dict(whisper_sha256=OTHER)):
            identity = dict(result['identity'], **change)
            rebound = dict(result, key=digest(identity), identity=identity, clock=identity['input_clock'])
            with self.subTest(change=change), self.assertRaises(ValueError):
                la.verify_audio_files(rebound)
        legacy = dict(result, actual_audio_range=[1., 2.])
        legacy.pop('pcm_measurement')
        write(self.out/'receipt.json', legacy)
        self.assertEqual(la.verify_audio_files(result), pcm())
        write(self.out/'receipt.json', dict(result, actual_audio_range=[1., 2.]))
        with self.assertRaises(ValueError):
            la.verify_audio_files(result)

    def test_changed_measurement_or_range_does_not_pass_on_cache_hit(self):
        result = la.transcribe.__wrapped__(*self.args)
        self.spawn.reset_mock()
        self.measure.return_value = pcm(100)
        with self.assertRaises(ValueError):
            la.transcribe.__wrapped__(*self.args)
        self.measure.return_value = pcm()
        write(self.out/'receipt.json', dict(result, actual_audio_range=[1., 2.]))
        with self.assertRaises(ValueError):
            la.transcribe.__wrapped__(*self.args)
        self.spawn.assert_not_called()

    def test_bad_pcm_stops_before_whisper(self):
        self.measure.return_value = pcm(0)
        with self.assertRaises(ValueError):
            la.transcribe.__wrapped__(*self.args)
        self.assertEqual(self.spawn.call_count, 1)
        self.assertFalse((self.out/'receipt.json').exists())


class PCMTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(la, 'require_isolated', return_value={'fixture': True}))
        path = self.enterContext(patch.object(la, 'local_file'))
        path.return_value.open.return_value.__enter__.return_value.read.return_value = b'fixture'
        reader = self.enterContext(patch.object(la.wave, 'open'))
        self.wav = reader.return_value.__enter__.return_value
        for method, value in (('getnchannels', 1), ('getsampwidth', 2), ('getframerate', 16000),
                              ('getcomptype', 'NONE'), ('getnframes', 3), ('readframes', b'abcdef')):
            getattr(self.wav, method).return_value = value

    def test_valid_complete_frames(self):
        measured = la._measure_pcm('fixture')
        self.assertEqual(measured, dict(pcm(3), wav_sha256=hashlib.sha256(b'fixture').hexdigest()))
        self.assertEqual(la.pcm_range(2., 3., measured), [2., 2. + 3 / 16000])
        self.assertEqual(la.pcm_range(2., 2.00018, measured), [2., 2.00018])
        self.assertEqual(la.pcm_range(.1, 1., pcm(3200)), [.1, .3])
        with self.assertRaises(ValueError):
            la.pcm_range(2., 2.0001, measured)

    def test_invalid_pcm_format_and_partial_framing_rejected(self):
        for method, invalid in (('getnchannels', 2), ('getsampwidth', 1), ('getframerate', 48000),
                                ('getcomptype', 'ULAW'), ('getnframes', 0), ('getnframes', 1920001),
                                ('readframes', b''), ('readframes', b'ab'), ('readframes', b'abcde'),
                                ('readframes', b'abcdefg')):
            with self.subTest(method=method, value=invalid), patch.object(self.wav, method, return_value=invalid):
                with self.assertRaises(ValueError):
                    la._measure_pcm('fixture')


if __name__ == '__main__':
    unittest.main(verbosity=2)
