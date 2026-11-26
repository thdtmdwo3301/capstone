"""Geometry-only tests for overlap avoidance; no display, camera or user files."""
import random
import sys
import unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from camera_layout import boxes_conflict, reflow_cameras


class CameraReflowTests(unittest.TestCase):
    def assert_valid(self,original,result,fixed,hidden=()):
        self.assertEqual(result[fixed],original[fixed])
        self.assertEqual(set(result),set(original))
        visible=[]
        for seat,box in result.items():
            self.assertEqual(box[2:],original[seat][2:])
            self.assertGreaterEqual(min(box[:2]),0)
            if seat in hidden:self.assertEqual(box,original[seat])
            else:visible.append(box)
        for index,box in enumerate(visible):
            for other in visible[index+1:]:self.assertFalse(boxes_conflict(box,other))

    def test_neighbor_moves_into_free_side_space_and_other_cards_stay(self):
        original={1:(0,0,410,200),2:(300,0,280,200),3:(0,300,280,200)}
        result=reflow_cameras(original,1,(1000,700))
        self.assertEqual(result[2],(420,0,280,200))
        self.assertEqual(result[3],original[3])
        self.assert_valid(original,result,1)

    def test_full_width_camera_pushes_others_below_without_loss(self):
        original={1:(0,0,1200,600),2:(300,0,280,200),3:(0,250,280,200)}
        result=reflow_cameras(original,1,(900,500))
        self.assert_valid(original,result,1)
        self.assertTrue(all(result[seat][1]>=610 for seat in (2,3)))

    def test_hidden_slots_do_not_reserve_space_or_change_geometry(self):
        original={1:(0,0,410,200),2:(300,0,280,200),3:(420,0,280,200)}
        result=reflow_cameras(original,1,(1000,700),hidden={3})
        self.assertEqual(result[2],original[3])
        self.assert_valid(original,result,1,{3})

    def test_many_seats_remain_separate_after_repeated_moves_and_resizes(self):
        rng=random.Random(20261126)
        for count in (7,16,64):
            layout={seat:((seat-1)%3*300,(seat-1)//3*200,290,190) for seat in range(1,count+1)}
            for _ in range(12):
                seat=rng.randrange(1,count+1)
                request=layout.copy()
                request[seat]=(rng.randrange(0,1000),rng.randrange(0,1200),rng.randrange(270,700),rng.randrange(170,500))
                result=reflow_cameras(request,seat,(1200,800))
                self.assert_valid(request,result,seat)
                self.assertEqual(result,reflow_cameras(request,seat,(1200,800)))
                self.assertEqual(result,reflow_cameras(result,seat,(1200,800)))
                layout=result


if __name__=='__main__':unittest.main()
