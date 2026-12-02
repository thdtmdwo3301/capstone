"""Supervisor camera wall for multiple examinee PCs; no score graph on the main screen."""
from __future__ import annotations
import argparse
import io
import socket
import subprocess
import sys
import time
import tkinter as tk
from tkinter import ttk, messagebox
from pathlib import Path
from uuid import uuid4
from PIL import Image, ImageTk

from camera_layout import reflow_cameras
from proctor_link import SupervisorServer, STALE_SEC
from monitor_health import VIDEO_MESSAGES
from reviewer_data import event_name
from ui_theme import apply_theme, header, BG


class CameraTile(tk.Frame):
    def __init__(self,parent,seat,select):
        super().__init__(parent,background='#dce3ee',padx=3,pady=3,cursor='hand2')
        self.seat=seat;self.frame_version=None;self.photo=None;self.selected=False;self.review_state=None
        body=ttk.Frame(self,padding=8);body.pack(fill='both',expand=True)
        self.heading=ttk.Frame(body,cursor='fleur');self.heading.pack(fill='x')
        self.title=ttk.Label(self.heading,text=f'카메라 {seat:02d} · 자리 {seat}',font=('Malgun Gothic',10,'bold'),cursor='fleur')
        self.title.pack(side='left')
        self.minimize_button=ttk.Button(self.heading,text='—',width=2)
        self.minimize_button.pack(side='right')
        self.review_button=ttk.Button(self.heading,text='근거',width=4)
        self.review_button.pack(side='right',padx=3)
        self.canvas=tk.Canvas(body,width=280,height=145,background='#172235',highlightthickness=0)
        footer=ttk.Frame(body);footer.pack(side='bottom',fill='x')
        self.grip=ttk.Label(footer,text='◢',cursor='size_nw_se',foreground='#64748b',font=('Malgun Gothic',14),padding=(3,0))
        self.grip.pack(side='right',anchor='se')
        self.status=ttk.Label(footer,text='연결 대기',style='Muted.TLabel')
        self.status.pack(side='left',fill='x',expand=True)
        self.canvas.pack(fill='both',expand=True,pady=6)
        for widget in (self,body,self.title,self.canvas,self.status):
            widget.bind('<Button-1>',lambda _,n=seat:select(n))
        self.canvas.bind('<Configure>',lambda _:setattr(self,'frame_version',None))
        self.show(None,time.monotonic())

    def show(self,state,now):
        self.review_state=state
        self.review_button.configure(state="normal" if state is not None and state.snapshot else "disabled")
        online=state is not None and state.online(now)
        video_status = getattr(state, 'video_status', '')
        fresh=online and state.frame and now-state.frame_at<STALE_SEC and video_status != 'CAMERA_READ_FAILED'
        pending=state is not None and not state.ended and state.snapshot and state.snapshot.latest and state.snapshot.latest.row['ReviewPending']=='1'
        flashing=online and now<state.blink_until and int(now/0.7)%2==0
        self.configure(background='#f5a524' if flashing else '#c64b55' if pending else '#315bdb' if self.selected else '#dce3ee')
        width=max(80,self.canvas.winfo_width());height=max(50,self.canvas.winfo_height())
        if fresh:
            if self.frame_version!=state.frame_version:
                with Image.open(io.BytesIO(state.frame)) as picture:
                    scale=min(width/picture.width,height/picture.height)
                    fitted=picture.resize((max(1,round(picture.width*scale)),max(1,round(picture.height*scale))),
                                          Image.Resampling.LANCZOS)
                    self.photo=ImageTk.PhotoImage(fitted,master=self.canvas)
                self.canvas.delete('all')
                self.canvas.create_image(width/2,height/2,image=self.photo)
                self.frame_version=state.frame_version
        else:
            self.photo=None;self.frame_version=None;self.canvas.delete('all')
            text='연결 대기' if state is None else '시험 종료' if state.ended else '영상 수신 대기' if online else '연결 끊김'
            if online and video_status == 'CAMERA_READ_FAILED':
                text = '카메라 수신 장애 · 시험 계속 중'
            self.canvas.create_text(width/2,height/2,text=text,fill='#cbd5e1',font=('Malgun Gothic',13))
        if state is None: status='응시자 PC가 연결되면 표시됩니다'
        elif state.ended: status='시험 종료 · 기록 확인 가능'
        elif not online: status='연결 끊김 · 확인 대기 유지' if pending else '연결 끊김 · 마지막 영상 표시 중단'
        elif pending: status='감독관 확인 필요'
        elif state.latest_event:
            status=f"{state.latest_event.row['WallTime'][11:19]} · {event_name(state.latest_event.kind)} +{state.latest_event.contribution:g}"
        else: status='감시 중 · 새 점수 사건 없음'
        if online and video_status in VIDEO_MESSAGES:
            status = VIDEO_MESSAGES[video_status][0] + (' · 감독관 확인 필요' if pending else '')
        self.status.configure(text=status,foreground='#a52a39' if pending else '#64748b')


class SupervisorApp:
    """Movable, resizable camera cards inside one supervisor workspace."""
    MIN_WIDTH=270
    MIN_HEIGHT=170
    GAP=10

    def __init__(self,root,server,seats=7):
        self.root=root;self.server=server;self.closed=False;self.tiles={};self.reviewers={}
        self.review_retries={}
        self.review_notice=tk.StringVar(master=root,value="")
        self.alerts=set();self.slot_count=max(1,min(64,seats));self.poll_id=None
        self.layouts={};self.minimized=set();self.dock_buttons={};self.active_seat=None
        self.gesture=None;self.gesture_base=None;self.home_layouts={}
        self.auto_layout=True;self.layout_initialized=False
        apply_theme(root,'감독관 실시간 화면',(1280,850),(930,640))
        outer=ttk.Frame(root,padding=18);outer.pack(fill='both',expand=True)
        top=ttk.Frame(outer);top.pack(fill='x',pady=(0,14))
        ttk.Label(top,text='실시간 시험 감독',style='Title.TLabel').pack(side='left')
        ttk.Button(top,text='응시자 연결 안내',command=self.connection_info).pack(side='right')
        self.arrange_button=ttk.Button(top,text='자동 정렬',command=self.arrange)
        self.arrange_button.pack(side='right',padx=8)
        self.seat_choice=tk.StringVar(master=root,value='자리 선택')
        self.picker=ttk.Combobox(top,textvariable=self.seat_choice,state='readonly',width=11)
        self.picker.pack(side='right',padx=4)
        self.picker.bind('<<ComboboxSelected>>',lambda _:self.select(self.picker.current()+1))
        self.summary=ttk.Label(outer,text='연결 대기',font=('Malgun Gothic',11))
        self.summary.pack(anchor='w',pady=(0,6))
        ttk.Label(outer,textvariable=self.review_notice,foreground='#a52a39',wraplength=1000).pack(anchor='w')
        ttk.Label(outer,text='이동·크기 조절 시 주변 창 자동 이동 · 영상/제목 더블클릭으로 원래 위치·크기 복원 · —로 접기',
                  style='Muted.TLabel').pack(anchor='w',pady=(0,10))
        self.dock=ttk.Frame(outer)
        ttk.Label(self.dock,text='접어 둔 자리',style='Muted.TLabel').pack(side='left',padx=(0,8))
        area=ttk.Frame(outer);area.pack(fill='both',expand=True)
        self.canvas=tk.Canvas(area,background=BG,highlightthickness=0)
        vertical=ttk.Scrollbar(area,orient='vertical',command=self.canvas.yview)
        horizontal=ttk.Scrollbar(area,orient='horizontal',command=self.canvas.xview)
        self.canvas.configure(yscrollcommand=vertical.set,xscrollcommand=horizontal.set)
        area.rowconfigure(0,weight=1);area.columnconfigure(0,weight=1)
        self.canvas.grid(row=0,column=0,sticky='nsew')
        vertical.grid(row=0,column=1,sticky='ns');horizontal.grid(row=1,column=0,sticky='ew')
        self.surface=tk.Frame(self.canvas,background=BG)
        self.surface_item=self.canvas.create_window((0,0),window=self.surface,anchor='nw')
        self.canvas.bind('<Configure>',self._viewport_changed)
        self._add_tiles(self.slot_count)
        root.protocol('WM_DELETE_WINDOW',self.close)
        self._poll()

    def _viewport_changed(self,event=None):
        if self.canvas.winfo_width()<50:return
        if not self.layout_initialized or self.auto_layout:
            self._grid_layout()
        else:
            self._update_surface()

    def _grid_layout(self):
        width=max(self.MIN_WIDTH,self.canvas.winfo_width())
        height=max(self.MIN_HEIGHT,self.canvas.winfo_height())
        columns=max(1,min(3,(width+self.GAP)//(self.MIN_WIDTH+self.GAP)))
        rows=max(1,(len(self.tiles)+columns-1)//columns)
        card_width=max(self.MIN_WIDTH,(width-self.GAP*(columns-1))//columns)
        card_height=max(self.MIN_HEIGHT,(height-self.GAP*(rows-1))//rows)
        for index,seat in enumerate(sorted(self.tiles)):
            self.layouts[seat]=(index%columns*(card_width+self.GAP),
                                index//columns*(card_height+self.GAP),card_width,card_height)
            self._place(seat)
        self.layout_initialized=True
        self.home_layouts=dict(self.layouts)
        self._update_surface()

    def _update_surface(self):
        visible=[box for seat,box in self.layouts.items() if seat not in self.minimized]
        width=max([self.canvas.winfo_width(),*[x+w for x,y,w,h in visible]])
        height=max([self.canvas.winfo_height(),*[y+h for x,y,w,h in visible]])
        self.canvas.itemconfigure(self.surface_item,width=width,height=height)
        self.canvas.configure(scrollregion=(0,0,width,height))

    def _place(self,seat):
        tile=self.tiles[seat]
        if seat in self.minimized:
            tile.place_forget();return
        x,y,width,height=self.layouts[seat]
        tile.place(x=x,y=y,width=width,height=height)
        tile.status.configure(wraplength=max(150,width-55))

    def _reflow(self,seat,box,base=None):
        source=dict(self.layouts)
        if base is not None:
            source.update({number:geometry for number,geometry in base.items() if number in source})
        source[seat]=box
        resolved=reflow_cameras(source,seat,(self.canvas.winfo_width(),self.canvas.winfo_height()),
                                hidden=self.minimized,gap=self.GAP)
        changed=[number for number,geometry in resolved.items() if self.layouts.get(number)!=geometry]
        self.layouts=resolved
        for number in set(changed+[seat]):self._place(number)
        self._update_surface()

    def restore_camera(self,seat):
        if seat not in self.home_layouts:return
        self.gesture=None;self.gesture_base=None;self.auto_layout=False
        self.select(seat)
        self._reflow(seat,self.home_layouts[seat])
        self._reveal(seat)
        return 'break'

    def _add_tiles(self,count):
        added=[]
        for seat in range(1,count+1):
            if seat in self.tiles:continue
            tile=CameraTile(self.surface,seat,self.select)
            self.tiles[seat]=tile;added.append(seat)
            tile.review_button.configure(command=lambda n=seat:self.review_seat(n))
            tile.minimize_button.configure(command=lambda n=seat:self.minimize(n))
            for widget in (tile.title,tile.heading,tile.canvas):
                widget.bind('<Double-Button-1>',lambda event,n=seat:self.restore_camera(n))
            for handle,mode in ((tile.heading,'move'),(tile.title,'move'),(tile.grip,'resize')):
                handle.bind('<ButtonPress-1>',lambda event,n=seat,m=mode:self._begin_gesture(n,m,event))
                handle.bind('<B1-Motion>',self._drag)
                handle.bind('<ButtonRelease-1>',self._end_gesture)
        if not added:return
        self.picker.configure(values=[f'카메라 {seat:02d}' for seat in sorted(self.tiles)])
        if self.auto_layout or not self.layout_initialized:
            self._grid_layout()
        else:
            # New seats never rearrange a layout the proctor has edited.
            bottom=max((y+h for x,y,w,h in self.layouts.values()),default=0)+self.GAP
            for index,seat in enumerate(added):
                self.layouts[seat]=(0,bottom+index*(self.MIN_HEIGHT+self.GAP),self.MIN_WIDTH,self.MIN_HEIGHT)
                self.home_layouts[seat]=self.layouts[seat]
                self._place(seat)
            self._update_surface()

    def select(self,seat):
        if seat not in self.tiles:return
        if seat in self.minimized:
            self.minimized.remove(seat)
            self.dock_buttons.pop(seat).destroy()
            if not self.minimized:self.dock.pack_forget()
            self._reflow(seat,self.layouts[seat])
        self.active_seat=seat
        self.seat_choice.set(f'카메라 {seat:02d}')
        states=self.server.registry.list_seats();now=time.monotonic()
        for number,tile in self.tiles.items():
            tile.selected=number==seat
            tile.show(states.get(number),now)
        self.tiles[seat].lift()
        self._reveal(seat)

    def _reveal(self,seat):
        # Make an off-screen card reachable from the seat picker.
        x,y,w,h=self.layouts[seat]
        full_width=max(1,self.surface.winfo_width());full_height=max(1,self.surface.winfo_height())
        left=self.canvas.canvasx(0);top=self.canvas.canvasy(0)
        if x<left or x+w>left+self.canvas.winfo_width():self.canvas.xview_moveto(x/full_width)
        if y<top or y+h>top+self.canvas.winfo_height():self.canvas.yview_moveto(y/full_height)

    def minimize(self,seat):
        if seat not in self.tiles or seat in self.minimized:return
        self.auto_layout=False;self.minimized.add(seat)
        self.tiles[seat].place_forget()
        button=ttk.Button(self.dock,text=f'카메라 {seat:02d}',command=lambda:self.select(seat))
        button.pack(side='left',padx=3)
        self.dock_buttons[seat]=button
        self.dock.pack(side='bottom',fill='x',pady=(8,0))
        self._update_surface()

    def arrange(self):
        self.gesture=None;self.gesture_base=None
        for button in self.dock_buttons.values():button.destroy()
        self.dock_buttons.clear();self.minimized.clear();self.dock.pack_forget()
        self.auto_layout=True
        self.root.update_idletasks()
        self._grid_layout()
        self.canvas.xview_moveto(0);self.canvas.yview_moveto(0)

    def _begin_gesture(self,seat,mode,event):
        self.select(seat)
        self.gesture=(seat,mode,event.x_root,event.y_root,self.layouts[seat])
        self.gesture_base=dict(self.layouts)
        return 'break'

    def _drag(self,event):
        if self.gesture is None:return
        seat,mode,start_x,start_y,(x,y,width,height)=self.gesture
        dx,dy=event.x_root-start_x,event.y_root-start_y
        if not dx and not dy and self.layouts==self.gesture_base:return
        self.auto_layout=False
        if mode=='move':
            x=max(0,x+dx);y=max(0,y+dy)
        else:
            width=max(self.MIN_WIDTH,width+dx);height=max(self.MIN_HEIGHT,height+dy)
        self._reflow(seat,(x,y,width,height),self.gesture_base)
        return 'break'

    def _end_gesture(self,event):
        self.gesture=None;self.gesture_base=None
        return 'break'

    def review_seat(self,seat):
        # Bind the judgment window to the session shown by this card, not a later lookup.
        state=self.tiles[seat].review_state
        if state is not None and state.snapshot:
            self.open_review(state.path,state.session_id,seat)

    def open_review(self,path,session_id,seat=None):
        if not Path(path).exists(): return
        key=str(Path(path).resolve())
        current=self.reviewers.get(key)
        if current and current.poll() is None:
            from review_session import _restore_review_window
            _restore_review_window(current.pid);return
        retry=self.review_retries.get(key)
        if retry and time.monotonic()<retry['next_at']:
            return False
        try:
            self.reviewers[key]=subprocess.Popen([sys.executable,str(Path(__file__).with_name('reviewer.py')),
                '--log',str(path),'--control-log',str(path),'--seat-label',f'자리 {seat}' if seat else ''],cwd=Path(__file__).parent,
                creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        except OSError as error:
            self._review_failed(key,path,session_id,seat,error)
            return False
        self.review_retries.pop(key,None)
        if not self.review_retries:
            self.review_notice.set('')
        return True

    def _review_failed(self,key,path,session_id,seat,error):
        self.review_retries[key]=dict(path=Path(path),session_id=session_id,seat=seat,
                                     next_at=time.monotonic()+5)
        self.review_notice.set(f'자리 {seat or "—"} 근거 창 실행 실패 · 5초 간격 재시도 · {str(error)[:120]}')

    def _retry_reviews(self,states,now):
        # A child can fail during imports even when Popen itself succeeded.
        for key,process in list(self.reviewers.items()):
            result=process.poll()
            if result is not None:
                self.reviewers.pop(key,None)
                if result != 0 and key not in self.review_retries:
                    state=next((s for s in states.values() if str(s.path.resolve())==key),None)
                    if state is not None:
                        self._review_failed(key,state.path,state.session_id,state.seat,
                                            f'검토창 프로세스 종료 코드 {result}')
        for key,retry in list(self.review_retries.items()):
            state=states.get(retry['seat'])
            if (not retry['path'].exists()
                    or (state is not None and state.session_id != retry['session_id'])):
                self.review_retries.pop(key,None)
                continue
            if now>=retry['next_at']:
                self.open_review(retry['path'],retry['session_id'],retry['seat'])
        if not self.review_retries:
            self.review_notice.set('')

    def _poll(self):
        if self.closed: return
        states=self.server.registry.list_seats();now=time.monotonic()
        self._retry_reviews(states,now)
        self._add_tiles(max([self.slot_count,*states.keys()]))
        online=pending=0
        for seat,tile in self.tiles.items():
            state=states.get(seat);tile.show(state,now)
            if state and state.online(now): online+=1
            if state and not state.ended and state.snapshot and state.snapshot.latest and state.snapshot.latest.row['ReviewPending']=='1':
                pending+=1
                alert_id = getattr(state, 'latest_review_id', None)
                if alert_id is None:  # Compatibility with manually loaded state.
                    alert_id = next((e.row['EventId'] for e in reversed(state.snapshot.events)
                                     if e.kind == 'REVIEW_REQUESTED'), '')
                key = (str(state.path), alert_id or 'pending')
                if key not in self.alerts:
                    self.alerts.add(key);self.root.deiconify();self.root.lift()
            button=self.dock_buttons.get(seat)
            if button is not None:
                needs_review=bool(state and not state.ended and state.snapshot and state.snapshot.latest and state.snapshot.latest.row['ReviewPending']=='1')
                button.configure(text=f'카메라 {seat:02d}' + (' · 확인 필요' if needs_review else ''),
                                 style='Danger.TButton' if needs_review else 'TButton')
        self.summary.configure(text=f'연결 {online}자리   ·   감독관 확인 필요 {pending}자리')
        self.poll_id=self.root.after(200,self._poll)

    def connection_info(self):
        dialog=tk.Toplevel(self.root);apply_theme(dialog,'응시자 연결 안내',(780,470),(700,430))
        panel=ttk.Frame(dialog,padding=22);panel.pack(fill='both',expand=True)
        header(panel,'같은 네트워크의 PC 연결','응시자 PC를 연결하세요','감독관 PC의 IP를 선택하고 연결 코드를 응시자 PC에 전달하세요.')
        addresses=['127.0.0.1']
        try: addresses=list(dict.fromkeys(socket.gethostbyname_ex(socket.gethostname())[2]+addresses))
        except OSError: pass
        host=tk.StringVar(master=dialog,value=next((a for a in addresses if not a.startswith('127.')),addresses[0]))
        ttk.Label(panel,text='감독관 PC IP · 127.0.0.1은 같은 PC에서 시험할 때만 사용').pack(anchor='w')
        picker=ttk.Combobox(panel,textvariable=host,values=addresses);picker.pack(fill='x',pady=8)
        code=tk.Text(panel,height=4,wrap='char',font=('Consolas',9));code.pack(fill='x')
        def update(*_):
            try: value=self.server.code(host.get().strip())
            except ValueError: value='올바른 IP 또는 호스트 이름을 입력하세요.'
            code.configure(state='normal');code.delete('1.0','end');code.insert('1.0',value);code.configure(state='disabled')
        def copy():
            try: value=self.server.code(host.get().strip())
            except ValueError: return
            dialog.clipboard_clear();dialog.clipboard_append(value)
        picker.bind('<<ComboboxSelected>>',update);picker.bind('<KeyRelease>',update);update()
        ttk.Label(panel,text='응시자 PC: 시작 화면 → 감독관 연결 → 코드 붙여넣기 → 고유 자리 번호 입력\n연결 코드는 이번 감독관 실행에만 유효합니다. 카메라 영상 파일은 저장하지 않습니다.',wraplength=720).pack(anchor='w',pady=12)
        ttk.Button(panel,text='연결 코드 복사',style='Primary.TButton',command=copy).pack(anchor='e')

    def close(self):
        if self.closed:return
        self.closed=True
        if self.poll_id is not None:
            self.root.after_cancel(self.poll_id)
        for process in self.reviewers.values():
            if process.poll() is None:
                try: process.terminate()
                except OSError: pass
        self.server.close();self.root.destroy()


def main():
    parser=argparse.ArgumentParser(description='여러 PC의 실시간 카메라 감독 화면')
    parser.add_argument('--host',default='0.0.0.0');parser.add_argument('--port',type=int,default=8765)
    parser.add_argument('--seats',type=int,default=7)
    parser.add_argument('--records',type=Path,default=Path(__file__).parent/'supervisor_records')
    args=parser.parse_args()
    root=tk.Tk();root.withdraw()
    try:
        server=SupervisorServer(args.records/uuid4().hex,args.host,args.port).start()
        SupervisorApp(root,server,args.seats);root.deiconify();root.mainloop()
    except (OSError,ValueError) as error:
        messagebox.showerror('감독관 화면 시작 실패',str(error),parent=root);root.destroy()


if __name__=='__main__':main()
