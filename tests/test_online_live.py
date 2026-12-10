import sys
import json
import tempfile
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from threading import Event

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'agent'))
from chart_policy import ChartOptions, ChartSelection
from online_policy import RoomClock, RoomInterrupted, retry_delay, final_selection, final_song
from online_live import OnlineFatal, OnlineLiveFlow
from song_catalog import BY_ID
from chart_worker import start_authorized_stage
from chart_store import ChartStore


class OnlinePolicyTests(unittest.TestCase):
    def test_missing_chart_downloads_once_then_uses_disk_cache(self):
        chart=[{'type':'BPM','beat':0,'bpm':120},{'type':'Single','beat':1,'lane':1}]
        selection=SimpleNamespace(song_id='test',difficulty='expert',
                                  song={'difficulties':{'expert':{'notes':1}}})
        response=Mock()
        response.__enter__=Mock(return_value=response)
        response.__exit__=Mock(return_value=False)
        response.read.return_value=json.dumps(chart).encode()
        with tempfile.TemporaryDirectory() as folder,patch('chart_store.urlopen',return_value=response) as fetch:
            store=ChartStore(folder)
            first,downloaded=store.get(selection)
            second,cached=store.get(selection)
            self.assertEqual(first,second)
            self.assertFalse(downloaded['cache_hit'])
            self.assertTrue(cached['cache_hit'])
            self.assertEqual(downloaded['sha256'],cached['sha256'])
            fetch.assert_called_once()
            self.assertTrue(fetch.call_args.args[0].full_url.endswith('/test/expert.json'))
            self.assertEqual([p.name for p in Path(folder).iterdir()],['test_expert.json'])

    def test_cancelled_chart_is_not_written_to_cache(self):
        chart=[{'type':'BPM','beat':0,'bpm':120},{'type':'Single','beat':1,'lane':1}]
        selection=SimpleNamespace(song_id='test',difficulty='expert',
                                  song={'difficulties':{'expert':{'notes':1}}})
        response=Mock()
        response.__enter__=Mock(return_value=response)
        response.__exit__=Mock(return_value=False)
        response.read.return_value=json.dumps(chart).encode()
        check=Mock(side_effect=[None,None,None,RuntimeError('cancelled after validation')])
        with tempfile.TemporaryDirectory() as folder,patch('chart_store.urlopen',return_value=response):
            with self.assertRaisesRegex(RuntimeError,'cancelled after validation'):
                ChartStore(folder).get(selection,check)
            self.assertEqual(list(Path(folder).iterdir()),[])

    def test_team_interface_has_difficulty_but_no_room_or_song_picker(self):
        sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'tools'))
        from update_chart_interface import update
        interface=update({'task':[],'option':{}})
        cases=interface['option']['谱面演出模式']['cases']
        team=next(c for c in cases if c['name']=='团队演出')
        self.assertEqual(team['option'],['谱面联网难度','谱面火不足策略'])
        coop=next(c for c in cases if c['name']=='协力演出')
        self.assertEqual(coop['option'],['谱面协力房间类别','谱面协力房间','谱面协力歌曲','谱面从收藏选择',*team['option']])

    def test_prefetch_covers_expert_and_only_available_special(self):
        catalog={'1':{'id':'1','difficulties':{'expert':{'available':True},'special':{'available':True}}},
                 '2':{'id':'2','difficulties':{'expert':{'available':True},'special':{'available':False}}}}
        store=ChartStore()
        store.get=Mock(side_effect=lambda selection,check,timeout:([],{'path':selection.song_id}))
        progress=Mock()
        with patch('song_catalog.BY_ID',catalog):
            result=store.prepare_online('special',lambda:None,progress)
        self.assertEqual(set(result),{('1','expert'),('1','special'),('2','expert')})
        progress.assert_any_call(3,3)

    def test_online_worker_never_clicks_single_player_start(self):
        controller=Mock()
        start_authorized_stage(controller,'online')
        controller.post_click.assert_not_called()
        start_authorized_stage(controller,'click')
        controller.post_click.assert_called_once_with(1130,616)

    def test_team_ignores_stale_single_player_song_choices(self):
        options=ChartOptions.parse({'mode':'team','song1':'invalid old choice','difficulty1':'special'})
        self.assertEqual(options.selections,())
        self.assertEqual(options.difficulties,('special',))
        self.assertEqual(options.songs_per_round,1)
        self.assertEqual(options.fire,1)
        self.assertEqual(options.shortage,'stop')
        self.assertIsNone(options.max_rounds)
        self.assertIsNone(ChartOptions.parse({'mode':'team','max_rounds':''}).max_rounds)

    def test_coop_ignores_stale_song_choice_and_uses_online_difficulty(self):
        options=ChartOptions.parse({'mode':'coop','song1':'invalid','difficulty1':'hard','fire':0})
        self.assertEqual(options.selections,())
        self.assertEqual(options.difficulties,('hard',))
        self.assertEqual(options.songs_per_round,1)

    def test_sp_falls_back_only_when_not_visible(self):
        song=next(s for s in BY_ID.values() if s['difficulties'].get('special',{}).get('available'))
        self.assertEqual(final_selection(song,'special',False).difficulty,'expert')
        self.assertEqual(final_selection(song,'special',True).difficulty,'special')
        self.assertEqual(final_selection(song,'hard',False).difficulty,'hard')

    def test_final_song_uses_actual_title_and_rejects_unknown(self):
        self.assertEqual(final_song('－HEROIC ADVENT－')['title'],'-HEROIC ADVENT-')
        with self.assertRaises(ValueError):
            final_song('this is not a song')
        self.assertEqual(final_song('魔法少女とチョコレト')['id'],'564')
        with self.assertRaises(ValueError):
            final_song('魔法少女とチ')
        self.assertEqual(final_song('金色ヘのプレリュード')['title'],'金色へのプレリュード')

    def test_ambiguous_song_requires_disambiguation(self):
        songs={str(i):{'id':str(i),'title':'same title','aliases':[],
                      'band':band,'band_aliases':[]} for i,band in enumerate(('A','B'))}
        with patch('online_policy.RECOGNITION_BY_ID',songs):
            with self.assertRaises(ValueError): final_song('same title')
            self.assertEqual(final_song('same title','B')['id'],'1')

    def test_room_timeout_is_absolute_until_actual_stage(self):
        clock=RoomClock(10)
        self.assertFalse(clock.expired(189.999))
        self.assertTrue(clock.expired(190))
        clock.started=True
        self.assertFalse(clock.expired(1000))
        self.assertEqual([retry_delay(i) for i in range(1,8)],[3,6,12,24,30,30,30])


class OnlineFlowTests(unittest.TestCase):
    def test_final_song_outside_cn_catalog_survives_repeated_confirmation(self):
        song={'id':'999999','title':'Global song','aliases':[],
              'difficulties':{'expert':{'available':True,'notes':1}}}
        self.assertNotIn(song['id'],BY_ID)
        with tempfile.TemporaryDirectory() as folder:
            flow=self.make_flow(folder)
            flow.snap=Mock()
            flow.reco=Mock(return_value=True)
            flow.text=Mock(return_value=song['title'])
            with patch('online_policy.RECOGNITION_BY_ID',{song['id']:song}):
                recognized=flow.read_final_song()
                selection=final_selection(recognized,'special',False)
                self.assertEqual(flow.read_final_song()['id'],selection.song_id)
            with patch('chart_policy.RECOGNITION_BY_ID',{song['id']:song}):
                self.assertIs(selection.song,song)
            self.assertEqual(selection.difficulty,'expert')
            self.assertEqual(flow.snap.call_count,4)

    def test_fire_check_rereads_inconsistency_without_guessing_or_spending(self):
        with tempfile.TemporaryDirectory() as folder:
            f=self.make_flow(folder)
            f.verify_final_selection=Mock()
            f.fire_preview=Mock(side_effect=[(9,3),(6,3)])
            f.fire_balance=Mock(return_value=6)
            f.tap=Mock()
            self.assertEqual(f.verify_chart_start(1,ChartSelection('646','expert'),3),6)
            self.assertEqual(f.verify_final_selection.call_count,2)
            f.tap.assert_not_called()

    def test_fire_check_rejects_persistent_mismatch_and_wrong_cost(self):
        for preview,balance in (((9,6),2),((6,6),6),((2,0),2)):
            with self.subTest(preview=preview),tempfile.TemporaryDirectory() as folder:
                f=self.make_flow(folder)
                f.verify_final_selection=Mock()
                f.fire_preview=Mock(return_value=preview)
                f.fire_balance=Mock(return_value=balance)
                with self.assertRaisesRegex(RuntimeError,'火数预览不符'):
                    f.verify_chart_start(1,ChartSelection('646','expert'),3)
                self.assertEqual(f.fire_preview.call_count,2)

    def test_fire_reread_aborts_if_room_changes(self):
        from costume_unlock import FlowError
        with tempfile.TemporaryDirectory() as folder:
            f=self.make_flow(folder)
            f.verify_final_selection=Mock(side_effect=[None,FlowError('联网确认页面已离开')])
            f.fire_preview=Mock(return_value=(9,3))
            f.fire_balance=Mock(return_value=6)
            with self.assertRaisesRegex(FlowError,'页面已离开'):
                f.verify_chart_start(1,ChartSelection('646','expert'),3)
            self.assertEqual(f.fire_preview.call_count,1)

    def test_confirmed_result_can_resume_cleanup_without_recounting(self):
        with tempfile.TemporaryDirectory() as folder:
            flow=self.make_flow(folder)
            flow.report['completed_rounds']=1
            flow.snap=Mock()
            flow.result_modals=Mock(return_value=False)
            flow.dismiss_talk=Mock(return_value=False)
            flow.reco=Mock(side_effect=lambda node: node=='OL_TeamHome')
            flow.hit_text=Mock(return_value=None)
            OnlineLiveFlow.settle_online(flow,{'counted':True})
            self.assertEqual(flow.report['completed_rounds'],1)

    def test_rank_modal_precedes_visible_background_next_button(self):
        with tempfile.TemporaryDirectory() as folder:
            flow=self.make_flow(folder)
            flow.snap=Mock()
            flow.result_modals=Mock(return_value=False)
            flow.dismiss_talk=Mock(return_value=False)
            flow.reco=Mock(side_effect=lambda node: node=='LV_RankUp')
            flow.hit_text=Mock(return_value=SimpleNamespace(box=[1000,630,150,50]))
            flow.tap_hit=Mock(side_effect=AssertionError('Clicked background control'))
            flow.tap=Mock(side_effect=RuntimeError('modal handled'))
            with self.assertRaisesRegex(RuntimeError,'modal handled'):
                OnlineLiveFlow.settle_online(flow,{})
            flow.tap.assert_called_once_with(640,526)
            flow.tap_hit.assert_not_called()
            flow.hit_text.assert_not_called()

    def test_title_waits_for_complete_repeated_match_without_clicking(self):
        with tempfile.TemporaryDirectory() as folder:
            flow=self.make_flow(folder)
            flow.snap=Mock()
            flow.reco=Mock(return_value=True)
            flow.text=Mock(side_effect=['魔法少女とチ','魔法少女とチョコレト','魔法少女とチョコレト'])
            flow.quick_tap=Mock()
            self.assertEqual(flow.read_final_song()['id'],'564')
            flow.quick_tap.assert_not_called()
            self.assertEqual(flow.snap.call_count,3)

    def test_title_read_stops_when_final_page_changes(self):
        with tempfile.TemporaryDirectory() as folder:
            flow=self.make_flow(folder)
            flow.snap=Mock()
            flow.reco=Mock(side_effect=[True,False])
            flow.text=Mock(return_value='魔法少女とチ')
            with self.assertRaisesRegex(RuntimeError,'页面已离开'):
                flow.read_final_song()
            flow.text.assert_called_once()

    def make_flow(self,folder):
        flow=OnlineLiveFlow(SimpleNamespace(tasker=SimpleNamespace(controller=None,stopping=False),
                                           get_node_data=lambda name:None),
                            ChartOptions.parse({'mode':'team','fire':0,'max_rounds':1}),folder)
        selection=ChartSelection.parse('306','expert')
        flow.store.prepare_online=Mock(side_effect=AssertionError('must not prefetch the song pool'))
        flow.prepare_final_chart=Mock(return_value={'duration':1,'cache_hit':True})
        for name in ('prepare_settings','await_final','save_frame','save_error_frame','settle_online','home','recover_room','pause'):
            setattr(flow,name,Mock())
        flow.read_final_selection=Mock(return_value=selection)
        def join():
            flow.report['attempts']+=1
            flow.current_attempt={'songs':[]}
            flow.report['rounds'].append(flow.current_attempt)
            flow.room_active=True
            return True
        flow.join_room=Mock(side_effect=join)
        flow.play_chart=Mock()
        return flow

    def test_exit_from_each_phase_retries_without_counting(self):
        for phase in ('await_final','read_final_selection','play_chart','settle_online'):
            with self.subTest(phase=phase),tempfile.TemporaryDirectory() as folder:
                flow=self.make_flow(folder)
                success=flow.read_final_selection.return_value if phase=='read_final_selection' else None
                getattr(flow,phase).side_effect=[RoomInterrupted('returned home'),success]
                flow.run()
                self.assertEqual(flow.report['attempts'],2)
                self.assertEqual(flow.report['completed_rounds'],1)
                self.assertEqual(flow.report['rounds'][0]['status'],'interrupted')
                flow.recover_room.assert_called_once()
                flow.pause.assert_called_once_with(3)

    def test_three_minute_room_retries(self):
        with tempfile.TemporaryDirectory() as folder:
            flow=self.make_flow(folder)
            flow.await_final.side_effect=[RoomInterrupted('房间3分钟未开演'),None]
            flow.run()
            self.assertEqual(flow.report['completed_rounds'],1)
            self.assertEqual(flow.report['retries'][0]['reason'],'房间3分钟未开演')

    def test_result_is_counted_only_once(self):
        with tempfile.TemporaryDirectory() as folder:
            flow=self.make_flow(folder)
            row={}
            flow.count_result(row)
            flow.count_result(row)
            self.assertEqual(flow.report['completed_rounds'],1)

    def test_disconnect_modal_precedes_background_home_and_confirms_interrupt(self):
        with tempfile.TemporaryDirectory() as folder:
            flow=self.make_flow(folder)
            flow.foreground_package=Mock(return_value='com.bilibili.star.bili')
            flow.snap=Mock()
            phase=[0]
            disconnected=SimpleNamespace(best_result=SimpleNamespace(text='连接已断开'))
            flow.reco=Mock(side_effect=lambda node: (
                disconnected if node=='OL_Disconnected' and phase[0]==0 else
                node=='CU_HomeBand' or node=='OL_LeaveConfirm' and phase[0]==1))
            buttons=[SimpleNamespace(box=[400,430,100,40]),SimpleNamespace(box=[700,430,100,40])]
            def hit(roi,pattern):
                if phase[0]==0 and pattern=='^中断$': return buttons[0]
                if phase[0]==1 and '^中断$' in pattern: return buttons[1]
            flow.hit_text=Mock(side_effect=hit)
            flow.tap_hit=Mock(side_effect=lambda button: phase.__setitem__(0,phase[0]+1))
            flow.tap=Mock(side_effect=lambda *point: phase.__setitem__(0,phase[0]+1))
            flow.recovery_dialog_button=Mock(side_effect=lambda box,action:
                                             buttons[1] if phase[0]==1 and action=='leave' else None)
            flow.back=Mock()
            OnlineLiveFlow.recover_room(flow)
            flow.tap_hit.assert_called_once_with(buttons[0])
            flow.tap.assert_called_once_with(750,450)
            flow.back.assert_not_called()

    def test_matching_with_disabled_back_uses_background_once(self):
        with tempfile.TemporaryDirectory() as folder:
            flow=self.make_flow(folder)
            flow.foreground_package=Mock(return_value='com.bilibili.star.bili')
            flow.snap=Mock()
            phase=[0]
            flow.reco=Mock(side_effect=lambda node: (
                node in ('OL_Matching','CU_Back') if phase[0]==0 else node=='CU_HomeBand'))
            flow.hit_text=Mock(return_value=None)
            flow.back=Mock()
            flow.background_room=Mock(side_effect=lambda:phase.__setitem__(0,1))
            OnlineLiveFlow.recover_room(flow)
            flow.back.assert_called_once()
            flow.background_room.assert_called_once()

    def test_failed_playback_pauses_and_interrupts_before_returning_home(self):
        import numpy as np
        with tempfile.TemporaryDirectory() as folder:
            flow=self.make_flow(folder)
            flow.foreground_package=Mock(return_value='com.bilibili.star.bili')
            flow.snap=Mock();flow.image=np.zeros((720,1280,3),dtype=np.uint8)
            flow.image[587:589,280:1000]=[255,255,0]
            phase=[0]
            interrupt=SimpleNamespace(box=[350,430,100,40])
            confirm=SimpleNamespace(box=[700,430,100,40])
            flow.reco=Mock(side_effect=lambda node: (node=='OL_LeaveConfirm' and phase[0]==2)
                           or (node=='CU_HomeBand' and phase[0]==3))
            def hit(roi,pattern):
                if phase[0]==1 and pattern in ('^暂停$','^中断$'):return interrupt
                if phase[0]==2 and '^中断$' in pattern:return confirm
                return None
            flow.hit_text=Mock(side_effect=hit)
            flow.recovery_pause_button=Mock(return_value=(1210,20,60,60))
            flow.recovery_dialog_button=Mock(side_effect=lambda box,action:
                interrupt if phase[0]==1 and action=='pause' else
                confirm if phase[0]==2 and action=='leave' else None)
            flow.tap=Mock(side_effect=lambda *args:phase.__setitem__(0,phase[0]+1))
            flow.tap_hit=Mock()
            flow.back=Mock();flow.background_room=Mock()
            OnlineLiveFlow.recover_room(flow)
            self.assertEqual([call.args for call in flow.tap.call_args_list],
                             [(1240,50),(400,450),(750,450)])
            flow.tap_hit.assert_not_called()
            flow.back.assert_not_called();flow.background_room.assert_not_called()

    def test_real_errors_and_user_stop_are_not_retried(self):
        with tempfile.TemporaryDirectory() as folder:
            flow=self.make_flow(folder)
            flow.play_chart.side_effect=RuntimeError('sync error or user stop')
            with self.assertRaises(RuntimeError): flow.run()
            flow.recover_room.assert_not_called()
            self.assertEqual(flow.report['completed_rounds'],0)

    def test_worker_fatal_never_recovers_even_if_diagnostic_capture_fails(self):
        with tempfile.TemporaryDirectory() as folder:
            flow=self.make_flow(folder)
            flow.save_error_frame=OnlineLiveFlow.save_error_frame.__get__(flow)
            flow.reco=Mock(return_value=None)  # The parent's old ready frame is irrelevant.
            flow.play_chart.side_effect=lambda *args: flow.handle_online_playback_error(
                {'fatal':True,'observer_error':'maintenance'})
            with patch('online_live.ChartLiveFlow.snap',side_effect=RuntimeError('capture failed')):
                with self.assertRaisesRegex(OnlineFatal,'maintenance'):
                    flow.run()
            flow.recover_room.assert_not_called()
            flow.reco.assert_not_called()
            self.assertEqual(flow.report['completed_rounds'],0)
            self.assertEqual(flow.current_attempt['reason'],'maintenance')
            self.assertEqual(flow.current_attempt['error_frame_error'],'capture failed')

    def test_chart_is_requested_only_after_final_selection(self):
        with tempfile.TemporaryDirectory() as folder:
            flow=self.make_flow(folder)
            calls=Mock()
            for name in ('join_room','await_final','read_final_selection','prepare_final_chart','play_chart'):
                calls.attach_mock(getattr(flow,name),name)
            flow.run()
            self.assertEqual([c[0] for c in calls.mock_calls],
                ['join_room','await_final','read_final_selection','prepare_final_chart','play_chart'])
            flow.prepare_final_chart.assert_called_once_with(flow.read_final_selection.return_value)
            flow.store.prepare_online.assert_not_called()

    def test_chart_failure_leaves_room_without_starting_playback(self):
        with tempfile.TemporaryDirectory() as folder:
            flow=self.make_flow(folder)
            flow.reco=Mock(return_value=None)
            flow.prepare_final_chart.side_effect=ValueError('invalid chart')
            with self.assertRaises(ValueError): flow.run()
            flow.join_room.assert_called_once()
            flow.recover_room.assert_called_once()
            flow.play_chart.assert_not_called()
            self.assertEqual(flow.report['rounds'][0]['status'],'failed')
            self.assertEqual(flow.report['completed_rounds'],0)

    def test_cached_chart_gets_exact_selection_without_an_extra_frame(self):
        with tempfile.TemporaryDirectory() as folder:
            flow=self.make_flow(folder)
            observed=[]
            flow.snap=Mock(side_effect=lambda:observed.append('snap'))
            flow.reco=Mock(side_effect=lambda name:observed.append('reco') or True)
            flow.store.get=Mock(return_value=([],{'path':'selected.json','cache_hit':True}))
            selection=flow.read_final_selection.return_value
            with patch('online_live.Thread',side_effect=lambda **kw:SimpleNamespace(start=kw['target'])):
                metadata=OnlineLiveFlow.prepare_final_chart(flow,selection)
            self.assertEqual(metadata['path'],'selected.json')
            self.assertEqual(flow.store.get.call_count,1)
            self.assertEqual(flow.store.get.call_args.args[0],selection)
            # Preparation sends no input. The fresh final check belongs to
            # play_chart after its worker is armed, not this cache-only step.
            flow.snap.assert_not_called()
            flow.reco.assert_not_called()
            self.assertEqual(set(flow.charts),{(selection.song_id,selection.difficulty)})
            flow.store.prepare_online.assert_not_called()

    def test_on_demand_wraps_network_and_validation_errors(self):
        for error in (TimeoutError('read timed out'),ValueError('bad notes'),OSError('disk full')):
            with self.subTest(error=error),tempfile.TemporaryDirectory() as folder:
                flow=self.make_flow(folder)
                flow.snap=Mock()
                flow.reco=Mock(return_value=True)
                flow.store.get=Mock(side_effect=error)
                with self.assertRaisesRegex(RuntimeError,'最终歌曲谱面准备失败'):
                    OnlineLiveFlow.prepare_final_chart(flow,flow.read_final_selection.return_value)
                self.assertFalse(flow.charts)

    def test_pending_download_aborts_when_final_page_changes(self):
        with tempfile.TemporaryDirectory() as folder:
            flow=self.make_flow(folder)
            flow.snap=Mock()
            flow.reco=Mock(return_value=False)
            with patch('online_live.Thread'):
                with self.assertRaisesRegex(RuntimeError,'页面已离开'):
                    OnlineLiveFlow.prepare_final_chart(flow,flow.read_final_selection.return_value)
            flow.snap.assert_called_once_with()
            flow.reco.assert_called_once_with('OL_FinalConfirm')
            self.assertFalse(flow.charts)

    def test_cached_chart_is_not_accepted_if_user_stops_during_load(self):
        with tempfile.TemporaryDirectory() as folder:
            flow=self.make_flow(folder)
            flow.snap=Mock()
            flow.store.get=Mock(return_value=([],{'path':'selected.json','cache_hit':True}))
            flow.check_stop=Mock(side_effect=[None,None,RuntimeError('user stopped')])
            with patch('online_live.Thread',side_effect=lambda **kw:SimpleNamespace(start=kw['target'])):
                with self.assertRaisesRegex(RuntimeError,'user stopped'):
                    OnlineLiveFlow.prepare_final_chart(flow,flow.read_final_selection.return_value)
            self.assertFalse(flow.charts)
            flow.snap.assert_not_called()

    def test_cached_chart_is_not_accepted_after_preparation_deadline(self):
        with tempfile.TemporaryDirectory() as folder:
            flow=self.make_flow(folder)
            flow.snap=Mock()
            flow.store.get=Mock(return_value=([],{'path':'selected.json','cache_hit':True}))
            with patch('online_live.Thread',side_effect=lambda **kw:SimpleNamespace(start=kw['target'])), \
                    patch('online_live.time.monotonic',side_effect=[0,0,13]):
                with self.assertRaisesRegex(RuntimeError,'超过12秒'):
                    OnlineLiveFlow.prepare_final_chart(flow,flow.read_final_selection.return_value)
            self.assertFalse(flow.charts)
            flow.snap.assert_not_called()

    def test_pending_download_network_timeout_keeps_its_error(self):
        # concurrent.futures.TimeoutError aliases built-in TimeoutError. A
        # completed network failure must not be mistaken for a pending wait.
        from concurrent.futures import Future
        future=Future()
        with tempfile.TemporaryDirectory() as folder:
            flow=self.make_flow(folder)
            flow.reco=Mock(return_value=True)
            flow.snap=Mock(side_effect=lambda:future.set_exception(TimeoutError('network read failed')))
            with patch('online_live.Future',return_value=future),patch('online_live.Thread'):
                with self.assertRaisesRegex(RuntimeError,'最终歌曲谱面准备失败：network read failed'):
                    OnlineLiveFlow.prepare_final_chart(flow,flow.read_final_selection.return_value)
            flow.snap.assert_called_once_with()
            self.assertFalse(flow.charts)

    def test_slow_download_does_not_block_room_exit_or_user_stop(self):
        for error in (RoomInterrupted('disconnected'),RuntimeError('user stopped')):
            with self.subTest(error=error),tempfile.TemporaryDirectory() as folder:
                flow=self.make_flow(folder)
                flow.reco=Mock(return_value=True)
                entered,release,finished=Event(),Event(),Event()
                def get(selection,check,timeout):
                    entered.set()
                    try:
                        release.wait(3)
                        check()
                        raise AssertionError('cancelled download was accepted')
                    finally:
                        finished.set()
                flow.store.get=Mock(side_effect=get)
                def snap():
                    if flow.snap.call_count>1:
                        self.assertTrue(entered.wait(1))
                        raise error
                flow.snap=Mock(side_effect=snap)
                try:
                    with self.assertRaisesRegex(type(error),str(error)):
                        OnlineLiveFlow.prepare_final_chart(flow,flow.read_final_selection.return_value)
                    self.assertFalse(finished.is_set())
                    self.assertFalse(flow.charts)
                finally:
                    release.set()
                    self.assertTrue(finished.wait(1))

    def test_download_deadline_does_not_wait_for_network_thread(self):
        with tempfile.TemporaryDirectory() as folder:
            flow=self.make_flow(folder)
            flow.snap=Mock()
            flow.reco=Mock(return_value=True)
            with patch('online_live.Thread'),patch('online_live.time.monotonic',side_effect=[0,0,13]):
                with self.assertRaisesRegex(RuntimeError,'超过12秒'):
                    OnlineLiveFlow.prepare_final_chart(flow,flow.read_final_selection.return_value)
            self.assertFalse(flow.charts)

    def test_unrecognized_song_leaves_room_before_stopping(self):
        with tempfile.TemporaryDirectory() as folder:
            flow=self.make_flow(folder)
            flow.reco=Mock(return_value=None)
            flow.read_final_selection.side_effect=ValueError('unknown title')
            with self.assertRaisesRegex(ValueError,'unknown title'):
                flow.run()
            flow.recover_room.assert_called_once()
            flow.play_chart.assert_not_called()
            self.assertEqual(flow.report['completed_rounds'],0)

    def test_background_app_stops_room_before_any_ui_action(self):
        with tempfile.TemporaryDirectory() as folder:
            flow=self.make_flow(folder)
            flow.foreground_package=Mock(return_value='com.mumu.launcher')
            flow.reco=Mock()
            with self.assertRaisesRegex(RoomInterrupted,'后台'):
                flow.guard_room()
            flow.reco.assert_not_called()

    def test_guard_keeps_absolute_timeout_across_room_pages(self):
        with tempfile.TemporaryDirectory() as folder:
            flow=self.make_flow(folder)
            flow.foreground_package=Mock(return_value='com.bilibili.star.bili')
            flow.reco=Mock(return_value=None)
            flow.room_clock=RoomClock(10)
            with patch('online_live.time.monotonic',return_value=190):
                with self.assertRaisesRegex(RoomInterrupted,'3分钟'):
                    flow.guard_room()
            flow.room_clock.started=True
            with patch('online_live.time.monotonic',return_value=600):
                flow.guard_room()

    def test_coop_room_powers_retry_transient_blank_power_then_succeed(self):
        with tempfile.TemporaryDirectory() as folder:
            flow=self.make_flow(folder)
            flow.snap=Mock()
            flow.reco=Mock(return_value=True)
            flow.pause=Mock()
            # First frame reads required 290000 but current power is still animating (blank).
            flow.text=Mock(side_effect=['290000','','290000','402114'])
            now=[0.]
            flow.pause.side_effect=lambda s:now.__setitem__(0,now[0]+s)
            with patch('online_live.time.monotonic',side_effect=lambda:now[0]):
                minimum,power=flow._read_coop_room_powers(timeout=4)
            self.assertEqual((minimum,power),(290000,402114))
            self.assertEqual(flow.snap.call_count,1)
            flow.pause.assert_called_once_with(.25)

    def test_coop_room_powers_stop_if_room_page_leaves_or_timeout_exhausted(self):
        with tempfile.TemporaryDirectory() as folder:
            flow=self.make_flow(folder)
            flow.snap=Mock(); flow.pause=Mock()
            flow.reco=Mock(return_value=None)
            flow.text=Mock(side_effect=['290000',''])
            with patch('online_live.time.monotonic',side_effect=[0.,0.1]):
                with self.assertRaisesRegex(RuntimeError,'页面已离开'):
                    flow._read_coop_room_powers(timeout=4)
            self.assertEqual(flow.snap.call_count,1)

        with tempfile.TemporaryDirectory() as folder:
            flow=self.make_flow(folder)
            flow.snap=Mock(); flow.reco=Mock(return_value=True)
            now=[0.]
            flow.pause=Mock(side_effect=lambda s:now.__setitem__(0,now[0]+s))
            flow.text=Mock(side_effect=lambda roi:'290000' if roi==[550,385,190,70] else '')
            with patch('online_live.time.monotonic',side_effect=lambda:now[0]):
                with self.assertRaisesRegex(RuntimeError,'无法确认当前综合能力：'):
                    flow._read_coop_room_powers(timeout=0.5)
            self.assertEqual(flow.snap.call_count,2)


if __name__=='__main__':
    unittest.main()
