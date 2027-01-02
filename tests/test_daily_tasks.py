import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'agent'))
from daily_policy import (integer, mission_page, remaining_draws, verify_exchange, verify_free_confirmation,
                          EXCHANGE_CATEGORIES, EXCHANGE_OPTION_NODES, selected_exchange_categories)
from daily_tasks import DailyFlow
from costume_unlock import CostumeFlow, FlowError


class DailyPolicyTests(unittest.TestCase):
    def test_mission_page_requires_a_valid_bounded_ratio(self):
        self.assertEqual(mission_page(' ２ / ３ '), (2, 3))
        for text in ('', '1', '0/3', '4/3', '1/0', '1/101', '1/3领取'):
            with self.assertRaises(ValueError):
                mission_page(text)

    def test_only_three_free_draws_and_strict_remaining(self):
        for text,value in [('剩余3回',3),('剩余 ２ 次',2),('剩余0回',0)]:
            self.assertEqual(remaining_draws(text),value)
        for text in ['剩余10回','免费','3','剩余-1回','剩余2回 250']:
            with self.assertRaises(ValueError): remaining_draws(text)

    def test_paid_or_unrelated_recruitment_is_rejected(self):
        for wording in ['每日3次免费', '每日最多3次免费', '每日 最多３次 免费']:
            verify_free_confirmation(wording+'！演出招募\n进行招募。确认吗？')
        for text in ['每天免费10连','演出招募 250星石','每日3次免费！演出招募 消耗250星石',
                     '每日最多3次免费！演出招募 消耗100星石',
                     '每日最多3次免费！演出招募 付费',
                     '每日最多3次免费！演出招募 2500星石',
                     '每日最多3次免费！其他招募', '每日最多10次免费！演出招募']:
            with self.assertRaises(ValueError): verify_free_confirmation(text)

    def test_exchange_guards_category_quantity_and_balance(self):
        for category in EXCHANGE_CATEGORIES:
            verify_exchange(category,1,100,20,80)
        for args in [('券',1,100,20,80),('背景',2,100,20,80),('背景',1,70,-10,80),
                     ('背景',1,100,21,80),('背景',1,100,100,0)]:
            with self.assertRaises(ValueError): verify_exchange(*args)
        for text in ['80星石','-1','8O','1/2']:
            with self.assertRaises(ValueError): integer(text)


class DailyFlowTests(unittest.TestCase):
    def test_real_mission_page_counters_including_disabled_last_arrow(self):
        root=Path(__file__).resolve().parents[1]
        if not (root/'assets/resource/model/ocr/rec.onnx').is_file():
            self.skipTest('Local OCR models required')
        from PIL import Image
        from maa.controller import CustomController
        from maa.custom_action import CustomAction
        from maa.resource import Resource
        from maa.tasker import Tasker
        frames=[]
        for n in range(1,4):
            frame=np.zeros((720,1280,3),dtype=np.uint8)
            frame[115:193,875:980]=np.asarray(Image.open(
                root/f'tests/fixtures/daily/mission_page_{n}.png').convert('RGB'))[:,:,::-1]
            frames.append(frame)
        class Controller(CustomController):
            def connect(self): return True
            def request_uuid(self): return 'mission-pages-fixtures'
            def screencap(self): return frames[0]
        resource=Resource();self.assertTrue(resource.post_bundle(root/'assets/resource').wait().succeeded)
        controller=Controller();self.assertTrue(controller.post_connection().wait().succeeded)
        tasker=Tasker();tasker.bind(resource,controller)
        actual=[]
        class Check(CustomAction):
            def run(self,ctx,argv):
                f=DailyFlow(ctx)
                for frame in frames:
                    f.image=frame
                    actual.append(f.mission_page())
                return True
        resource.register_custom_action('MissionPages',Check())
        self.assertTrue(tasker.post_task('MissionPages',{'MissionPages':{
            'action':'Custom','custom_action':'MissionPages'}}).wait().succeeded)
        self.assertEqual(actual,[(1,3),(2,3),(3,3)])

    def test_real_five_star_reveal_without_share_button(self):
        root=Path(__file__).resolve().parents[1]
        if not (root/'assets/resource/model/ocr/rec.onnx').is_file():
            self.skipTest('Local OCR models required')
        from PIL import Image
        from maa.controller import CustomController
        from maa.custom_action import CustomAction
        from maa.resource import Resource
        from maa.tasker import Tasker
        def read(name):
            return np.asarray(Image.open(root/'tests/fixtures'/name).convert('RGB'))[:,:,::-1].copy()
        frame=read('daily/five_star_reveal.png')
        class Controller(CustomController):
            def connect(self): return True
            def request_uuid(self): return 'five-star-reveal-fixture'
            def screencap(self): return frame
        resource=Resource();self.assertTrue(resource.post_bundle(root/'assets/resource').wait().succeeded)
        controller=Controller();self.assertTrue(controller.post_connection().wait().succeeded)
        tasker=Tasker();tasker.bind(resource,controller)
        checks=[]
        class Check(CustomAction):
            def run(self,context,argv):
                flow=DailyFlow(context)
                flow.image=frame
                checks.extend([bool(flow.reco('DY_FiveStarReveal')),
                               not bool(flow.reco('DY_MemberReveal'))])
                # Changing the card background behind the 5 stars (e.g., dark hair or white glow)
                # must still match via green_mask foreground stars.
                tpl=np.asarray(Image.open(root/'assets/resource/image/daily/FiveStarReveal.png').convert('RGB'))
                star_fg=~((tpl[:,:,0]==0)&(tpl[:,:,1]==255)&(tpl[:,:,2]==0))
                for bg in ((15,15,20),(245,245,245),(180,30,180)):
                    recolored=np.full_like(frame,bg,dtype=np.uint8)
                    patch=recolored[470:470+tpl.shape[0],765:765+tpl.shape[1]]
                    patch[star_fg]=frame[470:470+tpl.shape[0],765:765+tpl.shape[1]][star_fg]
                    flow.image=recolored
                    checks.append(bool(flow.reco('DY_FiveStarReveal')))
                for name in ('coop/ready.png','coop/group_result.png','notifications/costume.png'):
                    flow.image=read(name)
                    checks.append(not bool(flow.reco('DY_FiveStarReveal')))
                return all(checks)
        resource.register_custom_action('CheckFiveStar',Check())
        self.assertTrue(tasker.post_task('CheckFiveStar',{'CheckFiveStar':{
            'action':'Custom','custom_action':'CheckFiveStar'}}).wait().succeeded)
        self.assertEqual(checks,[True]*8)

    def test_free_recruit_scroll_avoids_fixed_promotion(self):
        f=self.flow();f.click=Mock();f.snap=Mock()
        f.image=np.zeros((720,1280,3),dtype=np.uint8)
        position=[0]
        def swipe(x,y1,y2):
            # The fixed promotion covers the old y=595 gesture origin.
            if x==130 and 300<=y2<y1<565:
                position[0]+=1
                f.image[100:565,28:229]=position[0]*30
        f.swipe=Mock(side_effect=swipe)
        f.reco=Mock(side_effect=lambda node:position[0]>=3)
        with patch('daily_tasks.time.sleep'):
            DailyFlow.select_free_recruit(f)
        self.assertEqual([c.args for c in f.swipe.call_args_list],
                         [(130,310,520)]+[(130,520,320)]*3)
        f.click.assert_called_with('DY_FreeTab')
        f.wait.assert_called_with('DY_FreeBanner')
        f.home.assert_not_called()

    def test_free_recruit_stops_at_unchanged_list_without_drawing(self):
        f=self.flow();f.click=Mock();f.snap=Mock();f.swipe=Mock()
        f.image=np.zeros((720,1280,3),dtype=np.uint8)
        f.reco=Mock(return_value=None)
        with patch('daily_tasks.time.sleep'), self.assertRaisesRegex(FlowError,'招募列表未找到'):
            DailyFlow.select_free_recruit(f)
        self.assertEqual([c.args for c in f.swipe.call_args_list],
                         [(130,310,520),(130,520,320)])
        f.tap.assert_not_called()

    def test_daily_pool_above_event_scan_end_is_found_without_reentry(self):
        for position, rewinds in ((2,0),(6,7)):
            with self.subTest(position=position):
                f=self.flow(); f.image=np.zeros((720,1280,3),dtype=np.uint8)
                state={'scroll':position, 'selected':False}
                def snap(*args):
                    f.image[100:565,28:229]=state['scroll']*30
                def swipe(x,y1,y2):
                    state['scroll']=max(0,state['scroll']+(-1 if y2>y1 else 1))
                    snap()
                def click(node):
                    self.assertEqual(node,'DY_FreeTab')
                    self.assertEqual(state['scroll'],2)
                    state['selected']=True
                f.snap=Mock(side_effect=snap); f.wait=Mock(side_effect=snap)
                f.swipe=Mock(side_effect=swipe); f.click=Mock(side_effect=click)
                f.reco=Mock(side_effect=lambda node:
                            node=='DY_FreeTab' and state['scroll']==2)
                with patch('daily_tasks.time.sleep'):
                    DailyFlow.select_free_recruit(f)
                self.assertTrue(state['selected'])
                self.assertEqual([c.args for c in f.swipe.call_args_list].count((130,310,520)),rewinds)
                f.home.assert_not_called()
                f.wait.assert_called_with('DY_FreeBanner')

    def test_real_invitation_claim_buttons_at_lower_position(self):
        root=Path(__file__).resolve().parents[1]
        if not (root/'assets/resource/model/ocr/rec.onnx').is_file():
            self.skipTest('Local OCR models required')
        from PIL import Image
        from maa.controller import CustomController
        from maa.custom_action import CustomAction
        from maa.resource import Resource
        from maa.tasker import Tasker
        frames=[np.asarray(Image.open(root/f'tests/fixtures/daily/{name}.png').convert('RGB'))[:,:,::-1].copy()
                for name in ('linked_invitation','return_invitation')]
        class Controller(CustomController):
            def connect(self): return True
            def request_uuid(self): return 'daily-claim-fixtures'
            def screencap(self): return frames[0]
        resource=Resource();self.assertTrue(resource.post_bundle(root/'assets/resource').wait().succeeded)
        controller=Controller();self.assertTrue(controller.post_connection().wait().succeeded)
        tasker=Tasker();tasker.bind(resource,controller)
        case=self;errors=[]
        class Check(CustomAction):
            def run(self,ctx,argv):
                try:
                    f=DailyFlow(ctx);f.wait=Mock();f.tap_hit=Mock()
                    for frame in frames:
                        f.image=frame
                        case.assertIsNone(f.hit_text([1020,100,252,96],'全部领取|一键领取'))
                        f.claim_mission_category('任意关系任务')
                    f.tap_hit.assert_not_called()
                    # An enabled button in the same place must still be claimed.
                    hit=f.hit_text([1020,100,252,190],'^(?:全部领取|一键领取)$')
                    case.assertIsNotNone(hit)
                    x,y,w,h=hit.box
                    enabled=frame.copy();enabled[y+2:y+h-2,max(1020,x-25):x-7]=255
                    f.image=enabled
                    f.finish_claim=Mock(side_effect=lambda _:setattr(f,'image',frame))
                    f.claim_mission_category('任意关系任务')
                    f.tap_hit.assert_called_once()
                    case.assertEqual(f.report['claims'],['任意关系任务'])
                    return True
                except Exception as exc:errors.append(repr(exc));return False
        resource.register_custom_action('DailyCheck',Check())
        job=tasker.post_task('DailyCheck',{'DailyCheck':{'action':'Custom','custom_action':'DailyCheck'}}).wait()
        self.assertTrue(job.succeeded,errors)

    def test_missions_visit_unknown_tabs_and_scroll_without_reclaiming(self):
        f=self.flow(); f.click=Mock(); f.claim_mission_category=Mock()
        first=[('新活动页',(150,210)),('任意新增页',(150,305))]
        second=[('任意新增页',(150,210)),('最后一页',(150,305))]
        f.mission_tabs=Mock(side_effect=[first,first,first,second,second])
        f.scroll_mission_tabs=Mock(side_effect=[False,True,False])
        f.ocr=Mock(side_effect=[[SimpleNamespace(text=name,box=[100,200,100,25])]
                               for name in ['新活动页','任意新增页','最后一页']])
        f.missions()
        self.assertEqual(f.report['mission_tabs'],['新活动页','任意新增页','最后一页'])
        self.assertEqual([c.args[0] for c in f.claim_mission_category.call_args_list],
                         f.report['mission_tabs'])
        self.assertEqual(f.report['status'],'finished')

    def test_missions_claim_later_pages_even_when_first_page_is_disabled(self):
        f=self.flow(); f.mission_page=Mock(return_value=(1,3))
        f.image=np.full((720,1280,3),128,dtype=np.uint8)
        button=SimpleNamespace(box=[1100,150,100,25])
        f.hit_text=Mock(return_value=button); f.tap_hit=Mock()
        def switch(page,direction):
            current=page[0]+direction
            f.mission_page.return_value=(current,3)
            f.image[:]=255 if current==3 else 128
            return current,3
        f.switch_mission_page=Mock(side_effect=switch)
        f.finish_claim=Mock(side_effect=lambda _:f.image.fill(128))
        f.claim_mission_category('多页任务')
        f.tap_hit.assert_called_once_with(button)
        self.assertEqual(f.report['claims'],['多页任务'])
        self.assertEqual([p['page'] for p in f.report['mission_pages']],[1,2,3])
        self.assertEqual(f.switch_mission_page.call_count,2)

    def test_missions_rewind_remembered_page_before_claiming_all_pages(self):
        f=self.flow(); f.mission_page=Mock(return_value=(3,3))
        checked=[]
        f.claim_mission_page=Mock(side_effect=lambda _:checked.append(f.mission_page()))
        def switch(page,direction):
            f.mission_page.return_value=(page[0]+direction,page[1])
            return f.mission_page()
        f.switch_mission_page=Mock(side_effect=switch)
        f.claim_mission_category('任务')
        self.assertEqual(checked,[(1,3),(2,3),(3,3)])
        self.assertEqual([c.args[1] for c in f.switch_mission_page.call_args_list],[-1,-1,1,1])

    def test_single_page_missions_do_not_navigate(self):
        f=self.flow(); f.claim_mission_page=Mock(); f.switch_mission_page=Mock()
        f.claim_mission_category('单页任务')
        f.claim_mission_page.assert_called_once_with('单页任务')
        f.switch_mission_page.assert_not_called()

    def test_mission_page_missing_counter_with_arrow_is_not_single_page(self):
        f=self.flow(); f.text=Mock(return_value=''); f.reco=Mock(return_value=True)
        f.require_clear_notification_overlay=Mock()
        with self.assertRaisesRegex(FlowError,'任务页码'):
            DailyFlow.mission_page(f)
        f.reco.return_value=None
        self.assertIsNone(DailyFlow.mission_page(f))

    def test_mission_switch_waits_for_expected_counter_without_reclicking(self):
        f=self.flow(); f.snap=Mock(); f.reco=Mock(return_value=True)
        f.require_clear_notification_overlay=Mock()
        f.mission_page=Mock(side_effect=[FlowError('transition'),(1,3),(2,3)])
        with patch('daily_tasks.time.sleep'):
            self.assertEqual(f.switch_mission_page((1,3),1),(2,3))
        f.tap.assert_called_once_with(955,142)

    def test_mission_switch_unchanged_or_wrong_page_fails_without_reclicking(self):
        for actual in ((1,3),(3,3),(2,4),None):
            f=self.flow(); f.snap=Mock(); f.reco=Mock(return_value=True)
            f.require_clear_notification_overlay=Mock()
            f.mission_page=Mock(return_value=actual)
            with patch('daily_tasks.time.monotonic',side_effect=[0,0,6]), patch('daily_tasks.time.sleep'):
                with self.assertRaisesRegex(FlowError,'未确认任务翻页'):
                    f.switch_mission_page((1,3),1)
            f.tap.assert_called_once()

    def test_mission_page_change_after_claim_is_not_silently_skipped(self):
        f=self.flow(); f.mission_page=Mock(side_effect=[(1,3),(2,3),(2,3),(3,3)])
        f.claim_mission_page=Mock(); f.switch_mission_page=Mock(return_value=(3,3))
        f.claim_mission_category('任务')
        self.assertEqual(f.claim_mission_page.call_count,3)
        f.switch_mission_page.assert_called_once_with((2,3),1)

    def test_missions_require_selected_tab_before_claiming(self):
        f=self.flow(); f.click=Mock(); f.claim_mission_category=Mock()
        f.scroll_mission_tabs=Mock(return_value=False)
        f.mission_tabs=Mock(return_value=[('新任务',(150,210))])
        f.ocr=Mock(return_value=[SimpleNamespace(text='其他任务',box=[100,200,100,25])])
        with self.assertRaisesRegex(FlowError,'未确认任务标签'):
            f.missions()
        f.claim_mission_category.assert_not_called()

    def test_mission_tab_geometry_groups_multiline_names_and_ignores_clipped_cards(self):
        f=self.flow(); f.image=np.zeros((720,1280,3),dtype=np.uint8)
        for top,bottom in ((80,151),(178,260),(270,353),(640,725)):
            f.image[top:bottom,35:276]=255
        f.ocr=Mock(return_value=[
            SimpleNamespace(text='任意',box=[110,195,80,24]),
            SimpleNamespace(text='新分类',box=[110,218,80,24]),
            SimpleNamespace(text='另一个页面',box=[100,294,120,26]),
            SimpleNamespace(text='不完整',box=[110,115,80,24]),
            SimpleNamespace(text='底部',box=[110,663,80,24])])
        self.assertEqual(f.mission_tabs(),[('任意新分类',(150,219)),('另一个页面',(150,311))])
        f.ocr.return_value=[]
        with self.assertRaisesRegex(FlowError,'不跳过此页'):
            f.mission_tabs()

    def test_empty_invitation_and_locked_missions_are_skipped_without_clicks(self):
        import re
        for category,text,reason in [('邀请邦友','输入邀请码','invitation_not_linked'),
                                     ('邀请邦友','创建邀请码','invitation_not_linked'),
                                     ('EX任务','此任务已被锁定','locked')]:
            f=self.flow();f.tap_hit=Mock()
            f.hit_text=Mock(side_effect=lambda roi,pattern:bool(re.search(pattern,text)))
            f.claim_mission_category(category)
            self.assertEqual(f.report['skipped_missions'],[{'category':category,'reason':reason}])
            f.tap_hit.assert_not_called()

    def test_unknown_missing_mission_button_still_fails(self):
        f=self.flow();f.hit_text=Mock(return_value=None);f.tap_hit=Mock()
        with self.assertRaisesRegex(FlowError,'没有已支持的领取按钮'):
            f.claim_mission_category('EX任务')
        f.tap_hit.assert_not_called()

    def flow(self):
        f=DailyFlow(SimpleNamespace(tasker=SimpleNamespace(controller=None,stopping=False),
                                   get_node_data=lambda node: {'attach': {'enabled': True}}))
        f.home=Mock()
        f.open_page=Mock()
        f.tap=Mock()
        f.wait=Mock()
        f.select_free_recruit=Mock()
        f.recruit_events=Mock()
        f.snap=Mock()
        f.reco=Mock(return_value=None)
        f.mission_page=Mock(return_value=None)
        f.hit_text=Mock(return_value=True)
        f.text=Mock(return_value='每日3次免费！演出招募')
        return f

    def test_exhausted_free_pool_never_clicks_recruit(self):
        f=self.flow(); f.free_remaining=Mock(return_value=0)
        f.recruit()
        f.tap.assert_not_called()
        f.home.assert_called_once()

    def test_remaining_counts_control_exact_number_of_submissions(self):
        f=self.flow(); f.free_remaining=Mock(side_effect=[2,1,0]); f.finish_draw=Mock()
        f.recruit()
        self.assertEqual(f.report['draws'],2)
        self.assertEqual(f.finish_draw.call_count,2)
        self.assertEqual([c.args for c in f.tap.call_args_list].count((770,476)),2)
        f.home.assert_called_once()

    def test_updated_free_confirmation_completes_draw(self):
        f=self.flow(); f.text.return_value='每日最多3次免费！演出招募 进行招募。确认吗？'
        f.free_remaining=Mock(side_effect=[1,0,0]); f.finish_draw=Mock()
        f.recruit()
        self.assertEqual(f.report['draws'],1)
        self.assertEqual([c.args for c in f.tap.call_args_list].count((770,476)),1)
        f.home.assert_called_once()

    def test_paid_confirmation_never_submits_draw(self):
        f=self.flow(); f.text.return_value='每日最多3次免费！演出招募 消耗100星石'
        f.free_remaining=Mock(return_value=3); f.finish_draw=Mock()
        with self.assertRaisesRegex(ValueError,'收费信息'):
            f.recruit()
        self.assertNotIn((770,476),[c.args for c in f.tap.call_args_list])
        f.finish_draw.assert_not_called()
        self.assertFalse(f.report.get('draw_in_flight',False))

    def test_uncertain_recruit_result_does_not_retry(self):
        f=self.flow(); f.free_remaining=Mock(return_value=2)
        f.finish_draw=Mock(side_effect=FlowError('result unknown'))
        with self.assertRaises(FlowError): f.recruit()
        self.assertEqual([c.args for c in f.tap.call_args_list].count((770,476)),1)
        self.assertTrue(f.report['draw_in_flight'])
        f.home.assert_not_called()

    def test_successful_draws_do_not_require_counter_decrement(self):
        f=self.flow(); f.free_remaining=Mock(return_value=2); f.finish_draw=Mock()
        f.recruit()
        self.assertEqual(f.report['draws'],3)
        self.assertEqual([c.args for c in f.tap.call_args_list].count((770,476)),3)
        self.assertFalse(f.report['draw_in_flight'])
        f.home.assert_called_once()

    def test_unreadable_daily_quota_does_not_block_verified_free_draw(self):
        f=self.flow();f.free_remaining=Mock(side_effect=[ValueError('blank'),0]);f.finish_draw=Mock()
        f.recruit()
        self.assertEqual(f.report['draws'],1)
        self.assertTrue(f.report['warnings'])
        self.assertEqual([c.args for c in f.tap.call_args_list].count((770,476)),1)

    def test_unreadable_daily_quota_does_not_allow_paid_confirmation(self):
        f=self.flow();f.free_remaining=Mock(side_effect=ValueError('blank'));f.finish_draw=Mock()
        f.text.return_value='每日最多3次免费！演出招募 消耗100星石'
        with self.assertRaisesRegex(ValueError,'收费信息'):
            f.recruit()
        f.finish_draw.assert_not_called()
        self.assertNotIn((770,476),[c.args for c in f.tap.call_args_list])

    def test_exchange_empty_top_finishes_each_category_without_scrolling(self):
        f=self.flow(); f.open_exchange=Mock(); f.select_exchange_category=Mock()
        f.ocr=Mock(return_value=[]); f.swipe=Mock(); f.image=np.zeros((720,1280,3),dtype=np.uint8)
        f.exchange()
        self.assertEqual([c.args[0] for c in f.select_exchange_category.call_args_list],list(EXCHANGE_CATEGORIES))
        f.swipe.assert_not_called()
        self.assertEqual(f.ocr.call_count,5)
        f.home.assert_called_once()

    def test_exchange_rechecks_top_after_each_purchase_then_stops(self):
        f=self.flow(); f.open_exchange=Mock(); f.select_exchange_category=Mock()
        first=SimpleNamespace(box=[250,492,42,25])
        second=SimpleNamespace(box=[490,492,42,25])
        f.ocr=Mock(side_effect=[[second,first],[second],[]])
        f.exchange_item=Mock(return_value=True); f.swipe=Mock()
        f.exchange(['背景'])
        self.assertEqual([c.args for c in f.exchange_item.call_args_list],
                         [('背景',first),('背景',second)])
        f.swipe.assert_not_called()
        self.assertEqual(f.report['status'],'finished')
        f.home.assert_called_once()

    def test_exchange_insufficient_balance_stops_without_next_category(self):
        f=self.flow(); f.open_exchange=Mock(); f.select_exchange_category=Mock()
        f.ocr=Mock(return_value=[SimpleNamespace(box=[250,492,42,25])])
        f.exchange_item=Mock(return_value=False)
        f.exchange()
        self.assertEqual(f.report['status'],'insufficient_stickers')
        f.select_exchange_category.assert_called_once_with('成员')
        f.home.assert_called_once()

    def test_exchange_only_visits_selected_categories(self):
        f=self.flow(); f.open_exchange=Mock(); f.select_exchange_category=Mock()
        f.ctx.get_node_data=lambda node: {'attach': {'enabled': node in (
            EXCHANGE_OPTION_NODES['表情'], EXCHANGE_OPTION_NODES['背景'])}}
        f.ocr=Mock(return_value=[]); f.swipe=Mock(); f.image=np.zeros((720,1280,3),dtype=np.uint8)
        f.exchange()
        self.assertEqual([c.args[0] for c in f.select_exchange_category.call_args_list],['表情','背景'])
        self.assertEqual(f.report['categories'],['表情','背景'])

    def test_no_categories_returns_home_without_opening_exchange(self):
        f=self.flow(); f.ctx.get_node_data=lambda node: {'attach': {'enabled': False}}
        f.open_exchange=Mock()
        f.exchange()
        f.open_exchange.assert_not_called(); f.home.assert_called_once(); f.tap.assert_not_called()
        self.assertEqual(f.report['status'],'no_categories_selected')

    def test_invalid_category_configuration_does_not_open_shop(self):
        for data in (None, {}, {'attach': {'enabled': 'true'}}):
            f=self.flow(); f.ctx.get_node_data=lambda node: data; f.open_exchange=Mock()
            with self.assertRaises(ValueError): f.exchange()
            f.open_exchange.assert_not_called()

    def test_ui_checkbox_combinations_preserve_every_selection(self):
        import itertools
        import json
        from copy import deepcopy
        root=Path(__file__).resolve().parents[1]
        interface=json.loads((root/'assets/interface.json').read_text(encoding='utf-8'))
        pipeline=json.loads((root/'assets/resource/pipeline/daily.json').read_text(encoding='utf-8'))
        option=interface['option']['贴纸交换分类']
        self.assertEqual(option['default_case'],list(EXCHANGE_CATEGORIES))
        for flags in itertools.product((False,True),repeat=5):
            selected=[c for c,enabled in zip(EXCHANGE_CATEGORIES,flags) if enabled]
            nodes=deepcopy(pipeline)
            for case in option['cases']:
                if case['name'] in selected:
                    for name,override in case['pipeline_override'].items():
                        nodes[name].update(override)
            self.assertEqual(selected_exchange_categories(SimpleNamespace(get_node_data=nodes.get)),selected)

    def test_costume_rewards_collected_once_after_batch(self):
        f=CostumeFlow(SimpleNamespace(tasker=SimpleNamespace(controller=None,stopping=False)),3)
        f.costume_character='A'; f.return_from_costumes=Mock(); f.collect_after_unlock=Mock()
        row={'before':1,'after':3}
        f.finish_character('A',row)
        f.return_from_costumes.assert_called_once_with('A')
        f.collect_after_unlock.assert_called_once_with('A')
        self.assertTrue(row['rewards_collected'])

    def test_costume_no_new_unlock_does_not_revisit_rewards(self):
        f=CostumeFlow(SimpleNamespace(tasker=SimpleNamespace(controller=None,stopping=False)),3)
        f.collect_after_unlock=Mock()
        f.finish_character('A',{'before':3,'after':3})
        f.collect_after_unlock.assert_not_called()

    def test_recruit_animation_and_modal_close_before_result(self):
        f=self.flow()
        scenes=iter(['skip','member','dimmed_result','items','result','banner'])
        current={}
        def snap():
            current['scene']=next(scenes)
            f.image=np.full((720,1280,3), 100 if current['scene']=='dimmed_result' else 255,dtype=np.uint8)
        def reco(node):
            matched = node in {
                'skip':{'DY_RecruitSkip'}, 'member':{'DY_MemberReveal'},
                'dimmed_result':{'DY_RecruitResult'},
                'items':{'DY_ObtainedHeader','DY_RecruitResult'},
                'result':{'DY_RecruitResult'},
                'banner':{'DY_FreeBanner'},
            }[current['scene']]
            return SimpleNamespace(box=[1177,34,48,48]) if matched else None
        f.snap=Mock(side_effect=snap); f.reco=Mock(side_effect=reco); f.click=Mock()
        with patch('daily_tasks.time.sleep'):
            f.finish_draw()
        f.click.assert_not_called()
        self.assertEqual([c.args for c in f.tap.call_args_list],[(1201,58),(985,570),(640,602),(1067,647)])
        f.wait.assert_not_called()

    def test_costume_notice_is_closed_before_recruit_result_without_resubmission(self):
        from PIL import Image
        f=self.flow(); state={'scene':'costume'}
        costume=np.array(Image.open(Path(__file__).parent/'fixtures/notifications/costume.png').convert('RGB'))[:,:,::-1].copy()
        def snap():
            f.image=costume.copy() if state['scene']=='costume' else np.full((720,1280,3),255,dtype=np.uint8)
        f.snap=Mock(side_effect=snap)
        f.ocr=Mock(return_value=[SimpleNamespace(text='获得服装',box=[400,140,130,35]),
                                SimpleNamespace(text='确定',box=[600,530,80,35])])
        f.reco=Mock(side_effect=lambda node:node=={'costume':'DY_RecruitResult',
                  'result':'DY_RecruitResult','banner':'DY_FreeBanner'}[state['scene']])
        def tap(x,y):
            state['scene']='result' if state['scene']=='costume' else 'banner'
        f.tap=Mock(side_effect=tap)
        with patch('daily_tasks.time.sleep'):
            f.finish_draw()
        self.assertEqual([c.args for c in f.tap.call_args_list],[(640,547),(1067,647)])
        f.free_remaining=Mock()
        self.assertNotIn((770,476),[c.args for c in f.tap.call_args_list])

    def recruit_scenes(self, scenes):
        f=self.flow()
        frames=iter(scenes)
        current={}
        def snap():
            current['node']=next(frames)
            f.image=np.full((720,1280,3),255,dtype=np.uint8)
        f.snap=Mock(side_effect=snap)
        f.reco=Mock(side_effect=lambda node: SimpleNamespace(box=[470,600,340,48])
                    if node==current['node'] else None)
        return f

    def test_obscured_skip_uses_cut_prompt_and_retries_missed_click(self):
        f=self.recruit_scenes(['DY_RecruitCut','DY_RecruitCut',
                               'DY_RecruitResult','DY_FreeBanner'])
        with patch('daily_tasks.time.monotonic',side_effect=range(0,100,4)):
            f.finish_draw()
        self.assertEqual([c.args for c in f.tap.call_args_list],
                         [(640,624),(640,624),(1067,647)])

    def test_result_return_is_retried_after_missed_click(self):
        f=self.recruit_scenes(['DY_RecruitResult','DY_RecruitResult','DY_FreeBanner'])
        with patch('daily_tasks.time.monotonic',side_effect=range(0,100,4)):
            f.finish_draw()
        self.assertEqual([c.args for c in f.tap.call_args_list],[(1067,647)]*2)

    def test_five_star_reveal_without_share_button_advances_to_result(self):
        f=self.recruit_scenes(['DY_FiveStarReveal','DY_RecruitResult','DY_FreeBanner'])
        f.finish_draw()
        self.assertEqual([c.args for c in f.tap.call_args_list],[(985,570),(1067,647)])
        self.assertEqual(f.report['draw_attempts'],{'member':1,'result':1})

    def test_stuck_navigation_stops_after_three_attempts_without_resubmitting(self):
        for node in ('DY_RecruitCut','DY_RecruitSkip','DY_MemberReveal','DY_FiveStarReveal',
                     'DY_ObtainedHeader','DY_RecruitResult'):
            with self.subTest(node=node):
                f=self.recruit_scenes(['loading']+[node]*4)
                f.free_remaining=Mock(return_value=3)
                with patch('daily_tasks.time.monotonic',side_effect=range(0,100,4)):
                    with self.assertRaisesRegex(FlowError,'点击 3 次'):
                        f.recruit()
                self.assertEqual(f.tap.call_count,5)  # Open, submit, three navigation attempts.
                self.assertEqual([c.args for c in f.tap.call_args_list].count((770,476)),1)
                self.assertTrue(f.report['draw_in_flight'])
                self.assertEqual(f.report['draws'],0)

    def test_navigation_retry_waits_before_clicking_again(self):
        f=self.recruit_scenes(['DY_RecruitCut','DY_RecruitCut',
                               'DY_RecruitResult','DY_FreeBanner'])
        with patch('daily_tasks.time.monotonic',side_effect=[0,1,1,2,2,3,3,4]), \
             patch('daily_tasks.time.sleep'):
            f.finish_draw()
        self.assertEqual([c.args for c in f.tap.call_args_list],[(640,624),(1067,647)])

    def test_unrecognized_or_premature_banner_times_out_without_clicking(self):
        for node in ('unknown','DY_FreeBanner'):
            with self.subTest(node=node):
                f=self.recruit_scenes([node])
                with patch('daily_tasks.time.monotonic',side_effect=[0,1,121]), \
                     patch('daily_tasks.time.sleep'):
                    with self.assertRaisesRegex(FlowError,'招募结果未确认'):
                        f.finish_draw()
                f.tap.assert_not_called()

    def test_gifts_claim_until_empty_then_return_home(self):
        f=self.flow(); f.click=Mock(); f.tap_hit=Mock()
        f.finish_claim=Mock()
        f.reco=Mock(side_effect=[False,False,True])
        f.gifts()
        self.assertEqual(f.report['claims'],['gifts','gifts'])
        self.assertEqual(f.tap_hit.call_count,2)
        self.assertEqual(f.home.call_count,2)
        self.assertEqual(f.report['status'],'finished')
        self.assertEqual([c.args for c in f.finish_claim.call_args_list],
                         [('DY_GiftHeader',),('DY_GiftHeader',)])

    @patch('notifications.time.sleep')
    def test_claim_accepts_costume_notice_without_generic_receipt(self,_):
        from PIL import Image
        source=Path(__file__).parent/'fixtures/notifications/gift_costume.png'
        for header in ('DY_GiftHeader','DY_MissionHeader'):
            with self.subTest(header=header):
                f=self.flow()
                frame=np.array(Image.open(source).convert('RGB'))[:,:,::-1].copy()
                empty=np.zeros_like(frame)
                frames=iter([frame,empty,empty])
                f.snap=Mock(side_effect=lambda:setattr(f,'image',next(frames)))
                # The list header remains visible behind the notification.
                f.reco=Mock(side_effect=lambda node:node==header)
                button=SimpleNamespace(text='确定',box=[607,529,65,30])
                f.ocr=Mock(return_value=[SimpleNamespace(text='获得服装',box=[399,139,116,29]),button])
                f.tap_hit=Mock()
                f.finish_claim(header)
                f.tap_hit.assert_called_once_with(button)
                f.tap.assert_not_called()
                self.assertEqual(f.snap.call_count,3)

    @patch('daily_tasks.time.sleep')
    def test_claim_handles_receipt_before_costume_notice(self,_):
        f=self.flow(); stages=iter(['receipt','costume','list'])
        f.snap=Mock(side_effect=lambda:setattr(f,'stage',next(stages)))
        f.dismiss_notifications=Mock(side_effect=lambda:f.stage=='costume')
        f.reco=Mock(side_effect=lambda node:node=={'receipt':'DY_ClaimedHeader','list':'DY_GiftHeader'}.get(f.stage))
        f.finish_claim('DY_GiftHeader')
        f.tap.assert_called_once_with(640,601)

    def test_claim_unknown_overlay_never_clicks_background(self):
        from test_notifications import panel
        f=self.flow(); f.image=panel(); f.snap=Mock()
        f.reco=Mock(return_value=False); f.ocr=Mock(return_value=[])
        with self.assertRaisesRegex(FlowError,'未识别的弹窗'):
            f.finish_claim('DY_GiftHeader')
        f.tap.assert_not_called()

    def test_claim_requires_result_even_if_list_is_visible(self):
        f=self.flow(); f.snap=Mock(); f.reco=Mock(side_effect=lambda node:node=='DY_GiftHeader')
        with patch('daily_tasks.time.monotonic',side_effect=[0,1,31]), patch('daily_tasks.time.sleep'):
            with self.assertRaisesRegex(FlowError,'不重复领取'):
                f.finish_claim('DY_GiftHeader')
        f.tap.assert_not_called()

    def test_claim_stuck_receipt_has_bounded_retries(self):
        f=self.flow(); f.snap=Mock(); f.reco=Mock(return_value=True)
        with self.assertRaisesRegex(FlowError,'未消失'):
            f.finish_claim('DY_GiftHeader')
        self.assertEqual(f.tap.call_count,3)

    def test_exchange_unconfirmed_submission_is_not_retried(self):
        f=self.flow(); f.tap_hit=Mock(); f.reco=Mock(return_value=True)
        f.text=Mock(return_value='日菜的房间')
        f.stable_integer=Mock(side_effect=[80,100,1,100,20,1,100,20])
        def wait(node,*args):
            if node=='DY_ExchangeSuccess': raise FlowError('confirmation lost')
        f.wait=Mock(side_effect=wait)
        with self.assertRaises(FlowError):
            f.exchange_item('背景',SimpleNamespace(box=[980,490,48,24]))
        self.assertEqual(f.report['exchanges'][0]['status'],'submitted')
        self.assertEqual([c.args for c in f.tap.call_args_list],[(770,582),(770,582)])
        f.home.assert_not_called()

    def test_exchange_success_is_not_gated_on_post_purchase_balance(self):
        f=self.flow(); f.tap_hit=Mock(); f.reco=Mock(return_value=True)
        f.text=Mock(return_value='日菜的房间')
        # Valid cost on both pages; refreshed balances need not be identical.
        f.stable_integer=Mock(side_effect=[80,100,1,120,40,1,130,50])
        self.assertTrue(f.exchange_item('背景',SimpleNamespace(box=[980,490,48,24])))
        self.assertEqual(f.report['exchanges'][0]['status'],'success_confirmed')
        self.assertEqual(f.stable_integer.call_count,8)

    @patch('daily_tasks.time.sleep')
    def test_required_number_read_retries_transient_blank_or_changing_ocr(self,_):
        for readings in (['','12','12'],['11','12','12']):
            f=self.flow();f.snap=Mock();f.text=Mock(side_effect=readings)
            self.assertEqual(f.stable_integer([0,0,10,10]),12)

    @patch('daily_tasks.time.sleep')
    def test_required_number_read_still_rejects_persistent_invalid_data(self,_):
        f=self.flow();f.snap=Mock();f.text=Mock(return_value='?')
        with self.assertRaisesRegex(FlowError,'无法读取稳定的数量'):
            f.stable_integer([0,0,10,10])
        self.assertEqual(f.text.call_count,4)


if __name__=='__main__': unittest.main()
