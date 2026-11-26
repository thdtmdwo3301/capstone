"""Free camera-window UI uses synthetic seats, with no camera or user records."""
import io
import sys
import tempfile
import time
import tkinter as tk
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from PIL import Image

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from camera_layout import boxes_conflict
from proctor_link import SeatState
from supervisor import SupervisorApp


class CameraLayoutTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.directory=Path(self.temp.name)
        now=time.monotonic()
        self.states={seat:SeatState(seat,f'{seat:032x}','a'*32,self.directory/str(seat)/'old.csv',
            last_seen=now,snapshot=SimpleNamespace(events=[],latest=SimpleNamespace(row={'ReviewPending':'0'})))
            for seat in range(1,8)}
        self.server=SimpleNamespace(registry=SimpleNamespace(list_seats=lambda:dict(self.states)),close=MagicMock())
        self.root=tk.Tk()
        self.app=SupervisorApp(self.root,self.server)
        self.root.update()

    def tearDown(self):
        self.app.close()
        self.temp.cleanup()

    def assert_no_overlap(self):
        boxes=[box for seat,box in self.app.layouts.items() if seat not in self.app.minimized]
        for index,box in enumerate(boxes):
            for other in boxes[index+1:]:self.assertFalse(boxes_conflict(box,other,self.app.GAP))

    def gesture(self,handle,dx,dy):
        x,y=handle.winfo_rootx()+5,handle.winfo_rooty()+5
        handle.event_generate('<ButtonPress-1>',x=5,y=5,rootx=x,rooty=y)
        handle.event_generate('<B1-Motion>',x=5+dx,y=5+dy,rootx=x+dx,rooty=y+dy)
        handle.event_generate('<ButtonRelease-1>',x=5+dx,y=5+dy,rootx=x+dx,rooty=y+dy)
        self.root.update()

    def test_click_does_not_resize_and_drag_moves_conflicting_neighbors(self):
        before=dict(self.app.layouts)
        self.app.tiles[1].canvas.event_generate('<Button-1>',x=20,y=20)
        self.root.update()
        self.assertEqual(self.app.active_seat,1)
        self.assertEqual(self.app.layouts,before)
        self.assertFalse(any(isinstance(widget,tk.Toplevel) for widget in self.root.winfo_children()))
        self.gesture(self.app.tiles[1].title,110,75)
        x,y,w,h=before[1]
        self.assertEqual(self.app.layouts[1],(x+110,y+75,w,h))
        for seat in range(2,8):
            self.assertEqual(self.app.layouts[seat][2:],before[seat][2:])
            if not boxes_conflict(self.app.layouts[1],before[seat],self.app.GAP):
                self.assertEqual(self.app.layouts[seat],before[seat])
        self.assert_no_overlap()
        self.assertFalse(self.app.auto_layout)
        self.assertFalse(any(self.directory.rglob('*')))

    def test_corner_resizes_independently_and_keeps_video_aspect_ratio(self):
        buffer=io.BytesIO()
        Image.new('RGB',(100,60),'#234567').save(buffer,format='JPEG')
        original=buffer.getvalue();now=time.monotonic()
        self.states[1]=replace(self.states[1],frame=original,frame_at=now,last_seen=now,frame_version=1)
        before=dict(self.app.layouts)
        tile=self.app.tiles[1]
        self.gesture(tile.grip,180,140)
        x,y,w,h=before[1]
        self.assertEqual(self.app.layouts[1],(x,y,w+180,h+140))
        for seat in range(2,8):
            self.assertEqual(self.app.layouts[seat][2:],before[seat][2:])
            if not boxes_conflict(self.app.layouts[1],before[seat],self.app.GAP):
                self.assertEqual(self.app.layouts[seat],before[seat])
        self.assert_no_overlap()
        tile.show(self.states[1],now)
        self.assertGreater(tile.photo.width(),100)
        self.assertAlmostEqual(tile.photo.width()/tile.photo.height(),100/60,delta=.01)
        self.assertLessEqual(tile.photo.width(),tile.canvas.winfo_width())
        self.assertLessEqual(tile.photo.height(),tile.canvas.winfo_height())
        self.assertEqual(self.states[1].frame,original)
        self.gesture(tile.grip,-2000,-2000)
        self.assertEqual(self.app.layouts[1][2:],(self.app.MIN_WIDTH,self.app.MIN_HEIGHT))

    def test_minimize_restore_and_arrange_preserve_evidence_and_pending_alert(self):
        self.gesture(self.app.tiles[1].title,80,50)
        geometry=self.app.layouts[1]
        self.states[1].snapshot.latest.row['ReviewPending']='1'
        self.app.tiles[1].minimize_button.invoke()
        self.root.update()
        self.assertFalse(self.app.tiles[1].winfo_ismapped())
        self.root.after_cancel(self.app.poll_id);self.app._poll();self.root.update()
        self.assertIn('확인 필요',self.app.dock_buttons[1].cget('text'))
        self.app.dock_buttons[1].invoke();self.root.update()
        self.assertTrue(self.app.tiles[1].winfo_ismapped())
        self.assertEqual(self.app.layouts[1],geometry)
        self.app.minimize(2)
        self.app.picker.current(1);self.app.picker.event_generate('<<ComboboxSelected>>')
        self.root.update()
        self.assertTrue(self.app.tiles[2].winfo_ismapped())
        self.app.minimize(3)
        self.app.arrange_button.invoke();self.root.update()
        self.assertFalse(self.app.minimized)
        self.assertTrue(all(tile.winfo_ismapped() for tile in self.app.tiles.values()))
        self.assertEqual(self.app.layouts[1][:2],(0,0))
        self.assertEqual(self.states[1].snapshot.latest.row['ReviewPending'],'1')
        self.assertFalse(any(self.directory.rglob('*')))

    def test_manual_layout_survives_resize_new_events_and_new_seat(self):
        self.gesture(self.app.tiles[1].title,900,550)
        before=dict(self.app.layouts)
        self.root.geometry('930x640');self.root.update()
        self.assertEqual(self.app.layouts,before)
        self.app._add_tiles(8);self.root.update()
        for seat,geometry in before.items():self.assertEqual(self.app.layouts[seat],geometry)
        self.assertEqual(len(self.app.tiles),8)
        self.app.picker.current(0);self.app.picker.event_generate('<<ComboboxSelected>>')
        self.root.update()
        self.assertGreater(self.app.canvas.canvasy(0),0)
        self.assertEqual(self.app.layouts[1],before[1])

    def test_resize_handle_and_event_status_remain_visible_at_minimum_size(self):
        tile=self.app.tiles[1]
        for width,height in (self.app.layouts[1][2:],(self.app.MIN_WIDTH,self.app.MIN_HEIGHT)):
            self.app.auto_layout=False
            self.app.layouts[1]=(0,0,width,height)
            self.app._place(1);self.root.update()
            for widget in (tile.grip,tile.status,tile.review_button,tile.minimize_button):
                self.assertTrue(widget.winfo_ismapped())
                self.assertGreater(widget.winfo_width(),5)
                self.assertLessEqual(widget.winfo_rooty()+widget.winfo_height(),tile.winfo_rooty()+tile.winfo_height())
                self.assertLessEqual(widget.winfo_rootx()+widget.winfo_width(),tile.winfo_rootx()+tile.winfo_width())

    def test_drag_updates_without_overlap_and_return_to_start_does_not_keep_pushing(self):
        before=dict(self.app.layouts)
        tile=self.app.tiles[1]
        start=SimpleNamespace(x_root=100,y_root=100)
        self.app._begin_gesture(1,'resize',start)
        for dx,dy in ((100,90),(220,150),(120,50),(0,0)):
            self.app._drag(SimpleNamespace(x_root=100+dx,y_root=100+dy))
            self.assert_no_overlap()
        self.assertEqual(self.app.layouts,before)
        self.app._end_gesture(start)

    def test_video_and_title_double_click_restore_home_without_changing_evidence(self):
        home=self.app.home_layouts[1]
        self.states[1].snapshot.latest.row['ReviewPending']='1'
        for index,name in enumerate(('canvas','title')):
            self.gesture(self.app.tiles[1].grip,180,140)
            self.gesture(self.app.tiles[1].title,100,80)
            self.assertNotEqual(self.app.layouts[1],home)
            widget=getattr(self.app.tiles[1],name)
            timestamp=10000+index*10000
            for tick in (timestamp,timestamp+120):
                widget.event_generate('<ButtonPress-1>',x=20,y=10,time=tick)
                widget.event_generate('<ButtonRelease-1>',x=20,y=10,time=tick+30)
            self.root.update()
            self.assertEqual(self.app.layouts[1],home)
            self.assert_no_overlap()
            self.assertIsNone(self.app.gesture)
        self.assertEqual(self.states[1].snapshot.latest.row['ReviewPending'],'1')
        self.assertFalse(any(self.directory.rglob('*')))

    def test_restoring_hidden_card_moves_new_occupant_and_auto_arrange_updates_home(self):
        home=self.app.layouts[1]
        self.app.minimize(1)
        self.app._reflow(2,home)
        self.app.select(1);self.root.update()
        self.assertEqual(self.app.layouts[1],home)
        self.assertNotEqual(self.app.layouts[2],home)
        self.assert_no_overlap()
        self.root.geometry('930x640');self.root.update()
        self.app.arrange();self.root.update()
        new_home=self.app.layouts[1]
        self.assertEqual(self.app.home_layouts[1],new_home)
        self.gesture(self.app.tiles[1].grip,150,100)
        self.app.restore_camera(1)
        self.assertEqual(self.app.layouts[1],new_home)
        self.assert_no_overlap()

    def test_judgment_opens_the_session_displayed_by_that_camera(self):
        old=self.states[1]
        self.app.tiles[1].show(old,time.monotonic())
        self.states[1]=replace(old,session_id='b'*32,path=self.directory/'1'/'new.csv')
        with patch.object(self.app,'open_review') as review:
            self.app.tiles[1].review_button.invoke()
            review.assert_called_once_with(old.path,old.session_id,1)
            self.app.tiles[1].show(self.states[1],time.monotonic())
            self.app.tiles[1].review_button.invoke()
            self.assertEqual(review.call_args.args,(self.states[1].path,'b'*32,1))


if __name__=='__main__':unittest.main()
