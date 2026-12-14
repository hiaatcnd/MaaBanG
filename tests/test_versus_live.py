"""Versus room choices, guarded submission and captured-screen regression."""
import tempfile
from dataclasses import replace
import unittest
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from interface_test_support import load_interface
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'agent'))
from chart_live import ChartLive
from chart_policy import ChartOptions, ChartSelection
from online_live import OnlineLiveFlow
from costume_unlock import FlowError
from song_catalog import BY_ID


class VersusTests(unittest.TestCase):
    def flow(self,folder,**values):
        return ChartLive().create_flow(
            SimpleNamespace(tasker=SimpleNamespace(controller=None,stopping=False)),
            {'mode':'versus',**values},folder)

    def test_versus_routes_to_online_playback_without_fixed_selection(self):
        with tempfile.TemporaryDirectory() as folder:
            flow=self.flow(folder)
            self.assertIsInstance(flow,OnlineLiveFlow)
            self.assertEqual(flow.playback_start_mode(),'online')
            self.assertEqual(flow.settings.selections,())
            self.assertEqual(flow.settings.songs_per_round,1)
            self.assertEqual(flow.entry_node,'OL_VersusEntry')

    def test_room_choices_are_independent_of_coop_and_ignore_hidden_event_song(self):
        options=ChartOptions.parse({'mode':'versus','versus_room':'free',
                                   'versus_song':'KING','coop_song':'306'})
        self.assertEqual(options.versus_song,'361')
        event=ChartOptions.parse({'mode':'versus','versus_room':'event','versus_song':'invalid'})
        self.assertEqual(event.versus_song,'')
        for values in ({'versus_room':'unknown'},{'versus_room_group':'unknown'},
                       {'versus_room':'free','versus_song':'999999'}):
            with self.subTest(values=values),self.assertRaises(ValueError):
                ChartOptions.parse({'mode':'versus',**values})

    def test_ui_aligns_coop_and_versus_options_and_uses_shared_catalog(self):
        interface=load_interface()
        modes=interface['option']['谱面演出模式']['cases']
        self.assertEqual([case['pipeline_override']['CL_mode']['attach']['value'] for case in modes],
                         ['free','tour_free','tour_fixed','team','coop','challenge','versus'])
        cases=interface['option']['谱面竞演房间']['cases']
        self.assertNotIn('option',cases[0])
        self.assertNotIn('option',cases[1])
        coop=next(case for case in modes if case['name']=='协力演出')
        versus=next(case for case in modes if case['name']=='竞演演出')
        self.assertEqual([name.replace('协力','竞演') for name in coop['option']],versus['option'])
        songs=interface['option']['谱面竞演歌曲']['cases']
        values={case['pipeline_override']['CL_versus_song']['attach']['value'] for case in songs}
        self.assertEqual(values,{'','current',*BY_ID})

    def test_event_room_never_submits_stale_free_or_coop_song(self):
        with tempfile.TemporaryDirectory() as folder:
            flow=self.flow(folder,versus_song='361',coop_song='306')
            flow.navigate_menu=Mock()
            self.assertFalse(flow.chooses_song)
            self.assertEqual(flow.requested_song,'')
            flow.prepare_settings()
            flow.navigate_menu.assert_not_called()

    def test_missing_requested_submission_cannot_authorize_final_page(self):
        with tempfile.TemporaryDirectory() as folder:
            flow=self.flow(folder,versus_room='free',versus_song='361')
            flow.snap=Mock()
            flow.reco=Mock(side_effect=lambda node:node=='OL_FinalConfirm')
            with self.assertRaisesRegex(FlowError,'未确认提交指定歌曲'):
                flow.await_final()

    def test_final_cost_uses_visible_preview_and_rejects_wrong_consumption(self):
        for cost,accepted in ((0,True),(1,False)):
            with self.subTest(cost=cost),tempfile.TemporaryDirectory() as folder:
                flow=self.flow(folder)
                flow.verify_final_selection=Mock()
                flow.fire_preview=Mock(return_value=(10,10-cost))
                flow.fire_balance=Mock(side_effect=AssertionError('No top counter on final page'))
                flow.pause=Mock()
                if accepted:
                    self.assertEqual(flow.verify_chart_start(1,ChartSelection('361','expert'),0),10)
                else:
                    with self.assertRaisesRegex(FlowError,'火数预览不符'):
                        flow.verify_chart_start(1,ChartSelection('361','expert'),0)

    def test_group_result_advances_without_counting_song_yet(self):
        with tempfile.TemporaryDirectory() as folder:
            flow=self.flow(folder,fire=0)
            flow.report['attempts']=1
            flow.snap=Mock();flow.result_modals=Mock(return_value=False)
            flow.dismiss_talk=Mock(return_value=False);flow.save_frame=Mock()
            flow.reco=Mock(side_effect=lambda node:node=='OL_CoopGroupResult')
            button=SimpleNamespace(text='下一步',box=[950,610,200,70])
            flow.hit_text=Mock(side_effect=lambda roi,pattern:button if '^下一步$' in pattern else None)
            flow.tap_hit=Mock(side_effect=RuntimeError('advanced group page'))
            with self.assertRaisesRegex(RuntimeError,'advanced group page'):
                flow.settle_online({})
            flow.tap_hit.assert_called_once_with(button)
            flow.save_frame.assert_called_once_with('group_result_attempt1.png')
            self.assertEqual(flow.report['completed_rounds'],0)

    def test_group_result_enables_adb_back_and_falls_back_to_next_with_bounded_retries(self):
        import numpy as np
        with tempfile.TemporaryDirectory() as folder:
            frame_group=np.full((720,1280,3),80,dtype=np.uint8)
            frame_judgment=np.full((720,1280,3),140,dtype=np.uint8)
            frame_room=np.full((720,1280,3),200,dtype=np.uint8)
            done_job=SimpleNamespace(succeeded=True)
            key_wait=Mock(return_value=done_job)
            click_wait=Mock(return_value=done_job)
            controller=SimpleNamespace(
                info={'type':'adb'},
                post_click=Mock(return_value=SimpleNamespace(wait=click_wait)),
                post_click_key=Mock(return_value=SimpleNamespace(wait=key_wait)),
            )
            flow=OnlineLiveFlow(
                SimpleNamespace(tasker=SimpleNamespace(controller=controller,stopping=False)),
                ChartOptions.parse({'mode':'versus','fire':0}),folder)
            flow.report['attempts']=1
            flow.result_modals=Mock(return_value=False)
            flow.dismiss_talk=Mock(return_value=False)
            flow.save_frame=Mock()
            flow.pause=Mock()
            flow.text=Mock(return_value='PERFECT 536')
            stage={'name':'group'}
            def snap():
                flow.image={'group':frame_group,'judgment':frame_judgment,'room':frame_room}[stage['name']]
                return flow.image
            flow.snap=Mock(side_effect=snap)
            flow.reco=Mock(side_effect=lambda node:(
                (stage['name']=='group' and node=='OL_CoopGroupResult') or
                (stage['name']=='room' and node==flow.home_node)))
            next_btn=SimpleNamespace(text='下一步',box=[950,610,200,70])
            def hit_text(roi,pattern):
                if stage['name']=='judgment' and 'GREAT|GOOD|BAD|MISS' in pattern:
                    return SimpleNamespace(text='GREAT',box=[690,300,80,30])
                if stage['name'] in ('group','judgment') and '^下一步$' in pattern:
                    return next_btn
                return None
            flow.hit_text=Mock(side_effect=hit_text)
            def on_tap_hit(btn):
                if stage['name']=='group':
                    stage['name']='judgment'
                elif stage['name']=='judgment':
                    stage['name']='room'
            flow.tap_hit=Mock(side_effect=on_tap_hit)
            row={}
            flow.settle_online(row)
            # BACK ran on group result (not stuck accelerating forever), stagnated,
            # then fell back to tapping 下一步 and confirmed personal judgment once.
            self.assertGreaterEqual(controller.post_click_key.call_count,2)
            self.assertEqual(flow.tap_hit.call_count,2)
            self.assertEqual(flow.report['completed_rounds'],1)
            self.assertTrue(row['counted'])
            self.assertEqual(row['status'],'result_confirmed')

    def test_captured_room_and_final_page_use_production_recognition(self):
        if not (ROOT/'assets/resource/model/ocr/rec.onnx').is_file():
            self.skipTest('Local OCR models required')
        import numpy as np
        from PIL import Image
        from maa.controller import CustomController
        from maa.custom_action import CustomAction
        from maa.resource import Resource
        from maa.tasker import Tasker
        frames={name:np.asarray(Image.open(ROOT/f'tests/fixtures/versus/{name}.png').convert('RGB'))[:,:,::-1].copy()
                for name in ('room_event','room_free','song','ready','ready_effects_off','daily_reward_choice','judgment')}
        frames['group_result']=np.asarray(Image.open(ROOT/'tests/fixtures/coop/group_result.png').convert('RGB'))[:,:,::-1].copy()
        current=[frames['room_event']]
        class Controller(CustomController):
            def connect(self): return True
            def request_uuid(self): return 'versus-fixture'
            def screencap(self): return current[0]
        resource=Resource();self.assertTrue(resource.post_bundle(ROOT/'assets/resource').wait().succeeded)
        controller=Controller();self.assertTrue(controller.post_connection().wait().succeeded)
        tasker=Tasker();tasker.bind(resource,controller)
        observed={};case=self
        with tempfile.TemporaryDirectory() as folder:
            class Check(CustomAction):
                def run(self,context,argv):
                    try:
                        flow=OnlineLiveFlow(context,ChartOptions.parse({'mode':'versus','fire':0}),folder)
                        flow.snap()
                        case.assertTrue(flow.reco(flow.home_node))
                        case.assertEqual(flow.selected_versus_room(),'event')
                        flow.tap_hit=Mock();flow.save_frame=Mock()
                        flow.choose_versus_room()
                        case.assertEqual(flow.report['versus_room_verified'],{'type':'event','group':'normal'})
                        current[0]=frames['room_free'];flow.snap()
                        case.assertEqual(flow.selected_versus_room(),'free')
                        flow.settings=replace(flow.settings,versus_room='free',versus_song='24')
                        current[0]=frames['song'];flow.snap()
                        flow.current_attempt={};flow.tap_hit.reset_mock()
                        case.assertTrue(flow.submit_coop_song())
                        case.assertTrue(flow.submit_coop_song())
                        case.assertEqual(flow.current_attempt['submitted_song'],'24')
                        flow.tap_hit.assert_called_once()
                        case.assertEqual(flow.tap_hit.call_args.args[0].text,'确定')
                        flow.settings=replace(flow.settings,versus_song='current')
                        flow.coop_song_submitted=False;flow.tap_hit.reset_mock()
                        flow.find_song=Mock(side_effect=AssertionError('Keep current selection'))
                        case.assertTrue(flow.submit_coop_song())
                        case.assertEqual(flow.current_attempt['submitted_song'],'current')
                        flow.tap_hit.assert_called_once()
                        case.assertEqual(flow.tap_hit.call_args.args[0].text,'确定')
                        current[0]=frames['ready'];flow.snap()
                        case.assertTrue(flow.reco('OL_FinalConfirm'))
                        case.assertEqual(flow.read_final_selection(),ChartSelection('785','expert'))
                        case.assertEqual(flow.verify_chart_start(1,ChartSelection('785','expert'),0),45)
                        current[0]=frames['ready_effects_off'];flow.snap()
                        flow.tap=Mock(side_effect=AssertionError('effects already disabled'))
                        flow.disable_mv(fresh=False)
                        flow.tap.assert_not_called()
                        current[0]=frames['daily_reward_choice'];flow.snap()
                        flow.tap_hit.reset_mock()
                        case.assertFalse(flow.dismiss_notifications())
                        with case.assertRaisesRegex(FlowError,'选择每日演出报酬'):
                            flow.result_modals()
                        flow.tap_hit.assert_not_called()
                        current[0]=frames['group_result']
                        flow.report['attempts']=1
                        flow.save_frame.reset_mock()
                        def advance(hit):
                            if current[0] is frames['group_result']:
                                current[0]=frames['judgment']
                            else:
                                current[0]=frames['room_event']
                        flow.tap_hit=Mock(side_effect=advance)
                        row={}
                        flow.settle_online(row)
                        case.assertEqual(flow.report['completed_rounds'],1)
                        case.assertTrue(row['counted'])
                        case.assertEqual(flow.tap_hit.call_count,2)
                        flow.save_frame.assert_any_call('group_result_attempt1.png')
                        flow.settle_online(row)
                        case.assertEqual(flow.report['completed_rounds'],1)
                        case.assertEqual(flow.tap_hit.call_count,2)
                        return True
                    except Exception as error:
                        observed['error']=repr(error)
                        return False
            resource.register_custom_action('VersusCheck',Check())
            job=tasker.post_task('VersusCheck',{'VersusCheck':{'action':'Custom','custom_action':'VersusCheck'}}).wait()
            self.assertTrue(job.succeeded,observed)


if __name__=='__main__':
    unittest.main()
