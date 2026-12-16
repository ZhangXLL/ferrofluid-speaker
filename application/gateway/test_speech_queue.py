"""I3 long-answer, media lifecycle and no-replay tests; no live services."""
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from .agent_adapter import Event
from .speech_render import render,from_completed,SpeechError
from .speech_queue import SpeechQueue,SpeechBudget
from .speech_fixture import LONG_ANSWER,FakeClock,MediaAuthority,FakePlayback
from .speech_group_client import PlaybackGroupClient


class SpeechContracts(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.path=str(Path(self.temp.name)/'ledger.db')
        self.clock=FakeClock();self.authority=MediaAuthority(self.clock)
        self.answer=render('answer_run',LONG_ANSWER)
        self.queue=SpeechQueue(self.path,clock=self.clock,sleep=self.clock.sleep)
        self.transport=FakePlayback(self.authority,self.clock)

    def play(self,budget=None):
        return self.queue.play(self.answer,self.authority.grant,self.authority,self.transport,budget or SpeechBudget())

    def test_200_to_300_chinese_characters_complete_three_segments_and_marker(self):
        self.assertGreaterEqual(len(LONG_ANSWER),200);self.assertLessEqual(len(LONG_ANSWER),320)
        self.assertGreaterEqual(len(self.answer.segments),3)
        result=self.play()
        self.assertEqual(result['status'],'completed');self.assertTrue(result['can_listen'])
        self.assertEqual(result['played_segments'],len(self.answer.segments))
        self.assertEqual(''.join(self.transport.sends),LONG_ANSWER)
        self.assertTrue(self.transport.sends[-1].endswith('末句核验：青松长播终点742。'))
        self.assertEqual(result['listen_calls'],0);self.assertEqual(result['device_actions'],0)
        self.assertLessEqual(result['queue_high_water'],2)

    def test_byte_bound_utf8_and_mapping_preserves_plain_source(self):
        answer=render('run','中'*63+'😀'+'e\u0301'*40+'。终点')
        self.assertEqual(''.join(s.text for s in answer.segments),answer.spoken)
        self.assertTrue(all(len(s.text.encode())<=192 for s in answer.segments))
        self.assertTrue(all(not s.text.startswith('\u0301') for s in answer.segments))
        self.assertEqual(answer.original,'中'*63+'😀'+'e\u0301'*40+'。终点')
        for segment in answer.segments:
            self.assertEqual(answer.original[segment.source_start:segment.source_end],segment.text)

    def test_url_code_list_decimal_render_and_source_mapping(self):
        text='## 数值3.14\n1. 温度20.5度。\n链接 https://fake.invalid/?token=SECRET\n~~~py\npassword=PRIVATE\n~~~\n末句。'
        answer=render('r',text)
        self.assertEqual(answer.original,text)
        self.assertIn('3.14',answer.spoken);self.assertIn('20.5',answer.spoken)
        self.assertNotIn('SECRET',answer.spoken);self.assertNotIn('PRIVATE',answer.spoken)
        self.assertIn('代码内容已保留',answer.spoken)
        self.assertEqual(answer.spans[0].source_start,0)
        self.assertEqual(answer.spans[-1].source_end,len(text))

    def test_only_committed_final_enters_speech_not_provisional_reasoning_tools(self):
        for kind in ('text_delta','tool_result','failed','cancelled','usage'):
            with self.assertRaises(SpeechError):from_completed(Event(kind,'r',dict(text='secret',truncated=False)))
        answer=from_completed(Event('completed','r',dict(text='<think>内部参数</think>你好。',truncated=False)))
        self.assertEqual(answer.spoken,'你好。')

    def test_device_fact_template_not_model_invented_success(self):
        event=Event('completed','r',dict(text='台灯已打开。',truncated=False,device_results=[
            dict(status='unknown',physical_state='unknown',retryable=False)]))
        answer=from_completed(event)
        self.assertEqual(answer.original,'台灯已打开。')
        self.assertIn('执行结果未知',answer.spoken);self.assertNotIn('已打开',answer.spoken)
        self.assertTrue(answer.authoritative_result)

    def test_secret_prose_refused_not_printed(self):
        for text in ('Bearer SECRETSECRET','api_key=SECRET','sk-abcdefghijklmnop'):
            with self.assertRaisesRegex(SpeechError,'sensitive'):render('r',text)

    def test_source_overflow_explicit_never_silent_truncate(self):
        with self.assertRaisesRegex(SpeechError,'source_limit'):render('r','中'*6000)

    def test_segment_budget_reports_exact_continuation_and_keeps_text(self):
        result=self.play(SpeechBudget(max_segments=2))
        self.assertEqual(result['status'],'limit_reached');self.assertEqual(result['continuation_segment'],2)
        self.assertFalse(result['can_listen']);self.assertTrue(result['full_text_retained'])
        self.assertEqual(len(self.transport.sends),2)

    def test_restart_same_answer_cannot_replay_and_does_not_begin(self):
        self.play();other=SpeechQueue(self.path,clock=self.clock,sleep=self.clock.sleep)
        device=FakePlayback(self.authority,self.clock)
        result=other.play(self.answer,self.authority.grant,self.authority,device)
        self.assertEqual(result['status'],'rejected');self.assertNotIn('begin',device.calls)

    def test_same_capture_other_agent_answer_cannot_speak_twice(self):
        self.play();other=SpeechQueue(self.path,clock=self.clock,sleep=self.clock.sleep)
        self.authority.grant=replace(self.authority.grant,run_id='other_run')
        result=other.play(render('other_run','不同答案'),self.authority.grant,self.authority,self.transport)
        self.assertEqual(result['status'],'rejected')

    def test_duplicate_queue_use_rejected(self):
        self.play()
        with self.assertRaisesRegex(SpeechError,'consumed'):self.play()

    def test_guard_held_blocks_next_segment_and_no_listen(self):
        self.transport.scenario='guard'
        result=self.play(SpeechBudget(segment_seconds=1))
        self.assertEqual(result['status'],'unknown');self.assertEqual(len(self.transport.sends),1)
        self.assertFalse(result['can_listen']);self.assertEqual(result['stop_attempts'],1)

    def test_segment_error_does_not_replay_first_or_execute_device(self):
        self.transport.scenario='error'
        result=self.play();self.assertEqual(result['status'],'unknown')
        self.assertEqual(len(self.transport.sends),2);self.assertEqual(result['played_segments'],1)
        self.assertEqual(result['device_actions'],0)
        self.assertEqual(result['segment_diagnostic']['status'],'error')
        self.assertEqual(result['segment_diagnostic']['index'],1)
        self.assertNotIn('text',result['segment_diagnostic'])

    def test_missing_submit_reply_is_unknown_never_retried(self):
        self.transport.scenario='ambiguous';result=self.play()
        self.assertEqual(result['status'],'unknown');self.assertEqual(result['attempted_tts'],2)
        self.assertEqual(self.transport.calls.count('stop'),1)

    def test_late_foreign_event_stops_no_new_segment(self):
        self.transport.scenario='late';result=self.play()
        self.assertEqual(result['reason'],'speech_late_or_foreign_event')
        self.assertEqual(result['played_segments'],1);self.assertEqual(len(self.transport.sends),2)

    def test_boot_change_invalidates_group(self):
        self.transport.scenario='reboot';result=self.play()
        self.assertEqual(result['status'],'unknown');self.assertEqual(result['played_segments'],1)

    def test_actual_pcm_capacity_independent_of_text_length(self):
        self.transport.scenario='overflow';result=self.play()
        self.assertEqual(result['reason'],'speech_pcm_capacity');self.assertEqual(len(self.transport.sends),1)

    def test_owner_changed_after_submission_stops_new_audio(self):
        self.transport.on_submit=lambda:setattr(self.authority,'changed',True)
        result=self.play();self.assertEqual(result['reason'],'speech_authority_changed')
        self.assertEqual(len(self.transport.sends),1);self.assertFalse(result['can_listen'])

    def test_deadline_late_played_not_accepted(self):
        self.transport.scenario='timeout';result=self.play()
        self.assertEqual(result['reason'],'speech_deadline');self.assertEqual(result['played_segments'],0)

    def test_desktop_stop_confirmed_no_further_segment(self):
        self.transport.on_poll=self.queue.cancel
        result=self.play();self.assertEqual(result['status'],'cancelled')
        self.assertEqual(len(self.transport.sends),1);self.assertFalse(result['can_listen'])

    def test_desktop_stop_without_guard_proof_stays_unknown(self):
        self.transport.on_poll=self.queue.cancel;self.transport.scenario='stop_unknown'
        result=self.play();self.assertEqual(result['status'],'unknown')
        self.assertFalse(result['can_listen'])

    def test_stop_before_start_never_posts(self):
        self.queue.cancel();result=self.play()
        self.assertEqual(result['status'],'rejected');self.assertEqual(self.transport.calls,[])

    def test_old_firmware_contract_refused_before_begin(self):
        self.transport.capabilities=lambda:dict(contract='old_speak')
        result=self.play();self.assertEqual(result['reason'],'speech_group_firmware_required')
        self.assertNotIn('begin',self.transport.calls)

    def test_media_completion_cannot_extend_action_or_listen_permission(self):
        self.authority.listen_allowed=False
        result=self.play();self.assertEqual(result['status'],'completed')
        self.assertFalse(result['can_listen']);self.assertEqual(result['listen_calls'],0)

    def test_tampered_answer_rejected_before_synthesis(self):
        self.answer=replace(self.answer,spoken='tampered')
        result=self.play();self.assertEqual(result['status'],'rejected');self.assertFalse(self.transport.calls)

    def test_unknown_error_contract_has_no_private_exception(self):
        def private():raise RuntimeError('api_key=DO_NOT_PRINT')
        self.transport.on_submit=private
        result=self.play();self.assertEqual(result['status'],'unknown')
        self.assertNotIn('DO_NOT_PRINT',str(result))

    def test_unpaired_tool_or_bad_final_refused(self):
        for data in (dict(text='你好',truncated=True),dict(text='你好',truncated=False,device_results=['bad'])):
            with self.assertRaises(SpeechError):from_completed(Event('completed','r',data))

    def test_invalid_budgets_rejected(self):
        for kw in (dict(max_segments=17),dict(queue_depth=3),dict(wall_seconds=True),dict(pcm_bytes=640002)):
            with self.assertRaises(SpeechError):SpeechBudget(**kw)

    def test_preflight_boot_mismatch_has_no_begin(self):
        caps=self.transport.capabilities()
        self.transport.capabilities=lambda:dict(caps,boot_id='e'*32)
        result=self.play()
        self.assertEqual(result['status'],'rejected');self.assertNotIn('begin',self.transport.calls)

    def test_status_poll_budget_stops_once_without_replaying(self):
        self.transport.scenario='guard'
        result=self.play(SpeechBudget(status_polls=2))
        self.assertEqual(result['status'],'unknown')
        self.assertEqual(result['reason'],'speech_status_poll_budget')
        self.assertEqual(result['status_polls'],2)
        self.assertEqual(result['stop_attempts'],1);self.assertEqual(len(self.transport.sends),1)

    def test_boolean_tts_session_is_not_integer_permit(self):
        original=self.transport.submit
        self.transport.submit=lambda *args:dict(original(*args),tts_session=True)
        result=self.play()
        self.assertEqual(result['reason'],'speech_submit_unconfirmed')
        self.assertEqual(len(self.transport.sends),1)

    def test_continuation_only_new_capture_can_play_remaining_segments(self):
        first=self.play(SpeechBudget(max_segments=2))
        self.authority.grant=replace(self.authority.grant,capture='e'*32,start_segment=first['continuation_segment'])
        queue=SpeechQueue(self.path,clock=self.clock,sleep=self.clock.sleep)
        device=FakePlayback(self.authority,self.clock)
        result=queue.play(self.answer,self.authority.grant,self.authority,device)
        self.assertEqual(result['status'],'completed')
        self.assertEqual(''.join(self.transport.sends+device.sends),self.answer.spoken)

    def test_unknown_restart_does_not_replay(self):
        self.transport.scenario='ambiguous';self.play()
        queue=SpeechQueue(self.path,clock=self.clock,sleep=self.clock.sleep)
        device=FakePlayback(self.authority,self.clock)
        result=queue.play(self.answer,self.authority.grant,self.authority,device)
        self.assertEqual(result['status'],'rejected');self.assertNotIn('begin',device.calls)

    def test_http_client_stop_posts_once_then_polls_without_listen(self):
        calls=[]
        class Dialog:
            session_id='b'*32;capture_id='c'*32
            def _http(inner,path,body=None):
                calls.append((path,body))
                return dict(status='stopping' if body else 'cancelled',group_id='g')
        client=PlaybackGroupClient(Dialog(),clock=self.clock,sleep=self.clock.sleep)
        client.group='g';client.run='r'
        self.assertEqual(client.stop('g')['status'],'cancelled')
        self.assertEqual(sum(body is not None for _,body in calls),1)
        self.assertEqual(calls[0][1]['op'],'stop')
        self.assertTrue(all('/media' in path for path,_ in calls))

    def test_closed_private_block_and_combining_clusters_do_not_speak_internals(self):
        answer=render('r','<analysis>private parameters</analysis>'+'中'*63+'👩🏽‍💻'+'🇨🇳'+'e\u0301'*8)
        self.assertNotIn('private',answer.spoken)
        self.assertEqual(''.join(s.text for s in answer.segments),answer.spoken)
        with self.assertRaisesRegex(SpeechError,'unclosed'):render('r','你好<think>private')


if __name__=='__main__':unittest.main()
