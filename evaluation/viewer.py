"""Tk presentation of production simulator frames."""
import json
import math
from pathlib import Path
import queue
import time
import tkinter as tk
from tkinter import ttk
from symbols import MARKERS, VEHICLE_STYLES, draw_symbol

BG = '#ffffff'
TEXT = '#1d2939'
MUTED = '#526173'
LANE_BOUNDARY = '#b2bcc7'
LANE_CENTER = '#d7dee6'


class Viewer:
    def __init__(self, static_map, messages=None, replay=None, output=None):
        self.map, self.messages = static_map, messages
        self.output = output
        self.process = None
        self.cases = {}
        self.current = None
        self.cursor = 0
        self.play_time = 0.0
        self.playing = True
        self.last_time = time.monotonic()
        self.scale = 1.0
        self.ox = self.oy = 0.0
        self.selected = None
        self.vehicle_items = {}
        self.trailed = -1
        self.scene_drawn = False
        self.root = tk.Tk()
        self.root.title('PORTSIM | 独立算法评估 | port_route_planning')
        self.root.geometry('1380x860')
        self.root.configure(bg=BG)
        top = tk.Frame(self.root, bg=BG)
        top.pack(fill='x')
        tk.Label(top, text='PORTSIM  /  独立算法评估', fg=TEXT, bg=BG,
                 font=('sans', 15, 'bold')).pack(side='left', padx=15, pady=12)
        for text, command in [('播放/暂停',self.toggle),('单步',self.single),
                              ('定位场景',self.fit_case),('全图',self.fit_map)]:
            ttk.Button(top, text=text, command=command).pack(side='left', padx=3)
        self.rate = ttk.Combobox(top, values=['0.5x','1x','2x','5x','10x','20x'], width=5, state='readonly')
        self.rate.set('1x')
        self.rate.pack(side='left', padx=8)
        self.choice = ttk.Combobox(top, state='readonly', width=38)
        self.choice.pack(side='left', padx=5)
        self.choice.bind('<<ComboboxSelected>>', self.change_case)
        self.status = tk.StringVar(value='初始化环境……')
        tk.Label(self.root, textvariable=self.status, fg=MUTED, bg=BG, anchor='w').pack(fill='x', padx=12)
        legend = tk.Frame(self.root, bg=BG)
        legend.pack(fill='x', padx=12, pady=6)
        for label, color in VEHICLE_STYLES.values():
            entry = tk.Frame(legend, bg=BG)
            entry.pack(side='left', padx=(0, 16))
            swatch = tk.Canvas(entry, width=16, height=12, bg=BG, highlightthickness=0)
            swatch.create_rectangle(0, 0, 16, 12, fill=color, outline='')
            swatch.pack(side='left')
            tk.Label(entry, text=label, fg=TEXT, bg=BG).pack(side='left', padx=(4, 0))
        body = tk.Frame(self.root, bg=BG)
        body.pack(fill='both', expand=True)
        self.canvas = tk.Canvas(body, bg=BG, highlightthickness=0)
        self.canvas.pack(side='left', fill='both', expand=True)
        panel = tk.Frame(body, bg=BG, width=310)
        panel.pack(side='right', fill='y')
        panel.pack_propagate(False)
        tk.Label(panel, text='车辆与事件', fg=TEXT, bg=BG, font=('sans',13,'bold')).pack(pady=10)
        self.details = tk.Text(panel, bg=BG, fg=TEXT, relief='flat', wrap='word', font=('monospace',10))
        self.details.pack(fill='both', expand=True, padx=10)
        self.timeline = tk.Scale(self.root, from_=0, to=1, orient='horizontal',
                                 bg=BG, fg=TEXT, troughcolor='#e5eaf0',
                                 highlightthickness=0, command=self.seek)
        self.timeline.pack(fill='x')
        tk.Label(self.root, text='滚轮缩放 · 左键拖动地图 · 点击车辆查看状态 · 绿色三角=起点，紫色菱形=终点。\n'
                 '播放/暂停与单步只控制显示；后台测试持续执行，完整记录始终保存。',
                 bg=BG, fg=MUTED).pack(pady=4)
        self.canvas.bind('<MouseWheel>', self.zoom)
        self.canvas.bind('<Button-4>', lambda e:self.zoom(e,1.15))
        self.canvas.bind('<Button-5>', lambda e:self.zoom(e,1/1.15))
        self.canvas.bind('<ButtonPress-1>', self.press)
        self.canvas.bind('<B1-Motion>', self.drag)
        self.canvas.bind('<ButtonRelease-1>', self.release)
        self.root.protocol('WM_DELETE_WINDOW', self.root.destroy)
        if replay:
            self.load_result(0, replay)
            self.status.set('回放模式：读取已保存结果，不运行算法')
            self.root.after(0,self.fit_case)
        self.root.after(100, self.poll)

    def add_case(self, index, scenario):
        if index not in self.cases:
            self.cases[index] = {'scenario':scenario,'frames':[],'definitions':{},'data':None}
            self.choice['values'] = [self.cases[k]['scenario']['scenario_id'] for k in sorted(self.cases)]
            if self.current is None:
                self.current = index
                self.choice.current(0)

    def load_result(self, index, path):
        data = json.loads(Path(path).read_text())
        self.add_case(index, data['scenario'])
        case = self.cases[index]
        case['data'] = data
        case['frames'] = data['result']['trajectories']
        from problems.port_route_planning.environment.world import validate_inputs
        _, rows = validate_inputs(data['scenario']['inputs'],data['scenario']['seed'])
        case['definitions'] = {r['id']:r for r in rows}
        if self.current == index:
            self.cursor = min(self.cursor,max(0,len(case['frames'])-1))
            self.render_scene()
            self.render_frame()

    def change_case(self, event=None):
        self.current = sorted(self.cases)[self.choice.current()]
        self.cursor = 0
        self.play_time = 0.0
        self.selected = None
        self.render_scene()
        self.fit_case()

    def xy(self, x, y):
        return self.ox+x*self.scale, self.oy-y*self.scale

    def fit(self, points):
        if not points:
            return
        self.root.update_idletasks()
        xs, ys = zip(*points)
        x0,x1,y0,y1 = min(xs)-20,max(xs)+20,min(ys)-20,max(ys)+20
        width,height = max(200,self.canvas.winfo_width()),max(200,self.canvas.winfo_height())
        self.scale = min(width/max(1,x1-x0),height/max(1,y1-y0))*.9
        self.ox = width/2-(x0+x1)/2*self.scale
        self.oy = height/2+(y0+y1)/2*self.scale
        self.render_scene()
        self.render_frame()

    def fit_map(self):
        self.fit([p for lane in self.map['lanes'].values() for p in lane['points']])

    def fit_case(self):
        if self.current is None:
            return self.fit_map()
        case=self.cases[self.current]
        points=[]
        for r in case['definitions'].values():
            points += [(r['start']['x'],r['start']['y']),(r['goal']['x'],r['goal']['y'])]
            points += r.get('reference',[])
        if case['frames']:
            points += [(v['x'],v['y']) for v in case['frames'][0]['vehicles']]
        self.fit(points)

    def render_scene(self):
        c=self.canvas
        c.delete('all')
        # Original centerlines/boundaries provide port_sim map detail without importing its engine.
        from problems.port_route_planning.environment.world import road_map
        road=road_map()
        for boundary in road.raw['geometry']['laneBoundaryMap'].values():
            points=boundary.get('points') or []
            if len(points)>1:
                c.create_line(*[q for p in points for q in self.xy(p['x'],p['y'])],
                              fill=LANE_BOUNDARY,width=1,tags=('world','map'))
        for lane in self.map['lanes'].values():
            points=lane['points']
            if len(points)>1:
                c.create_line(*[q for p in points for q in self.xy(*p)],fill=LANE_CENTER,tags=('world','map'))
        if self.current is not None:
            for key,r in self.cases[self.current]['definitions'].items():
                for label,symbol in [('start','start'),('goal','goal')]:
                    p=r[label];x,y=self.xy(p['x'],p['y'])
                    draw_symbol(c,symbol,x,y,5,tags=('world','endpoint'))
                    c.create_text(x+8,y-8,text=key+(' 起' if label=='start' else ' 终'),anchor='w',
                                  fill=MARKERS[symbol],tags=('world','endpoint'))
        self.vehicle_items={}
        self.trailed=-1
        self.scene_drawn=True

    def render_frame(self):
        if self.current is None:
            return
        case=self.cases[self.current]
        if not case['frames']:
            return
        index=max(0,min(int(self.cursor),len(case['frames'])-1))
        frame=case['frames'][index]
        c=self.canvas
        if index < self.trailed:
            c.delete('trail');self.trailed=-1
        # Reconstruct trails when seeking, retain a bounded number of canvas items per car.
        if index != self.trailed:
            c.delete('trail')
            trails={}
            stride=max(1,index//700)
            for f in case['frames'][:index+1:stride]:
                for v in f['vehicles']:
                    trails.setdefault(v['id'],[]).extend(self.xy(v['x'],v['y']))
            for key,coords in trails.items():
                row=case['definitions'].get(key)
                if row and len(coords)>=4:
                    _, color=VEHICLE_STYLES[row['kind'],row['role']]
                    c.create_line(*coords,fill=color,width=1,tags=('world','trail'))
            self.trailed=index
        from problems.port_route_planning.environment.world import SPECS
        c.delete('vehicle')
        for v in frame['vehicles']:
            key=v['id'];r=case['definitions'].get(key)
            if not r:
                continue
            spec=SPECS[r['kind'],r['loaded']]
            co,si=math.cos(v['heading']),math.sin(v['heading'])
            points=[]
            for u,w in ((spec.length/2,spec.width/2),(spec.length/2,-spec.width/2),
                        (-spec.length/2,-spec.width/2),(-spec.length/2,spec.width/2)):
                points.extend(self.xy(v['x']+u*co-w*si,v['y']+u*si+w*co))
            _, color=VEHICLE_STYLES[r['kind'],r['role']]
            c.create_polygon(*points,fill=color,outline='',tags=('world','vehicle',key))
            x,y=self.xy(v['x'],v['y'])
            c.create_line(x,y,*self.xy(v['x']+co*spec.length/2,v['y']+si*spec.length/2),
                          arrow='last',fill='#ffffff',tags=('world','vehicle',key))
            font=('sans',10,'bold') if key==self.selected else ('sans',10)
            c.create_text(x,min(points[1::2])-8,text=key+(' ✓' if v['arrived'] else ''),
                          fill=TEXT,font=font,tags=('world','vehicle',key))
        self.timeline.configure(to=max(1,len(case['frames'])-1))
        if int(self.timeline.get())!=index:
            self.timeline.set(index)
        data=case['data']
        summary=data['result']['context']['summary'] if data else None
        lines=['场景：'+case['scenario']['scenario_id'],
               '显示时间：%.1f s / step %d' % (frame['time'],frame['step']),
               '已到达：%d' % sum(v['role']=='candidate' and v['arrived'] for v in frame['vehicles'])]
        if data:
            lines += ['结果：'+('通过' if data['correctness']['passed'] else '未通过'),
                      '终止：'+str(summary['termination']),data['correctness']['explanation']]
        key=self.selected
        v=next((v for v in frame['vehicles'] if v['id']==key),None)
        if v:
            row=case['definitions'][key]
            label, _=VEHICLE_STYLES[row['kind'],row['role']]
            lines += ['', '选中：'+key,'类别：'+label,'归属：'+v['role'],
                      '坐标：(%.2f, %.2f) m' % (v['x'],v['y']),
                      '速度：%.3f m/s' % v['speed'],
                      '朝向：%.2f°' % math.degrees(v['heading']),
                      '转向：%.2f°' % math.degrees(v['steering'])]
            if data and index < len(data['result']['decisions']):
                decision=data['result']['decisions'][index]
                control=decision.get('applied',{}).get(key,{})
                lines += ['控制（该帧之后）：',json.dumps(control.get('requested',{}),ensure_ascii=False),
                          '限幅：'+str(control.get('saturated'))]
        if data:
            events=[e for e in data['result']['context']['events'] if e['time']<=frame['time']]
            lines += ['', '最近事件：']+[json.dumps(e,ensure_ascii=False) for e in events[-6:]]
        self.details.configure(state='normal');self.details.delete('1.0','end')
        self.details.insert('1.0','\n'.join(lines));self.details.configure(state='disabled')

    def seek(self, value):
        if self.current is not None and int(float(value))!=int(self.cursor):
            self.cursor=int(float(value))
            frames=self.cases[self.current]['frames']
            if frames:self.play_time=frames[min(int(self.cursor),len(frames)-1)]['time']
            self.render_frame()

    def toggle(self):
        self.playing=not self.playing

    def single(self):
        self.playing=False
        if self.current is not None and self.cases[self.current]['frames']:
            frames=self.cases[self.current]['frames']
            self.cursor=min(len(frames)-1,int(self.cursor)+1)
            self.play_time=frames[self.cursor]['time']
            self.render_frame()

    def press(self, e):
        self.press_at=(e.x,e.y)
        self.canvas.scan_mark(e.x,e.y)

    def drag(self, e):
        # Explicit offsets keep map coordinates aligned with freshly drawn vehicles.
        x,y=self.press_at;dx,dy=e.x-x,e.y-y
        self.canvas.move('world',dx,dy);self.ox+=dx;self.oy+=dy;self.press_at=(e.x,e.y)

    def release(self, e):
        best=None
        if self.current is not None and self.cases[self.current]['frames']:
            frame=self.cases[self.current]['frames'][min(int(self.cursor),len(self.cases[self.current]['frames'])-1)]
            for v in frame['vehicles']:
                x,y=self.xy(v['x'],v['y']);d=math.hypot(x-e.x,y-e.y)
                if d<25 and (best is None or d<best[0]):best=(d,v['id'])
        if best:self.selected=best[1];self.render_frame()

    def zoom(self, e, factor=None):
        factor=factor or (1.15 if e.delta>0 else 1/1.15)
        self.canvas.scale('world',e.x,e.y,factor,factor)
        self.ox=e.x+(self.ox-e.x)*factor;self.oy=e.y+(self.oy-e.y)*factor;self.scale*=factor
        self.render_frame()

    def poll(self):
        if self.messages is not None:
            for _ in range(500):
                try:packet=self.messages.get_nowait()
                except queue.Empty:break
                kind=packet['type'];index=packet.get('index')
                if kind=='case':
                    self.add_case(index,packet['scenario'])
                    self.status.set('后台测试中：'+packet['scenario']['scenario_id']+'；显示可独立暂停或回放')
                elif kind=='initial':
                    case=self.cases[index];case['definitions']=packet['definitions'];case['frames']=[packet['frame']]
                    if self.current==index:self.fit_case()
                elif kind=='frame':
                    if index in self.cases:self.cases[index]['frames'].append(packet['frame'])
                elif kind=='result':self.load_result(index,packet['path'])
                elif kind=='complete':self.status.set('测试完成，完整结果已保存：'+packet['output'])
                elif kind=='error':self.status.set('测试失败：'+packet['error'])
            if self.process is not None and not self.process.is_alive():
                # Recover final packets even when live queue was full. Disk holds complete frames.
                for index,path in enumerate(sorted(Path(self.output).glob('case_*/result.json'), key=lambda p:int(p.parent.name.split('_')[1]))):
                    if index not in self.cases or self.cases[index]['data'] is None:self.load_result(index,path)
                error=Path(self.output)/'error.json'
                if error.exists():self.status.set('测试失败：'+json.loads(error.read_text())['error'])
                else:self.status.set('测试完成。可切换场景、拖动时间轴回放。结果：'+str(self.output))
                self.process=None
        now=time.monotonic();elapsed=min(.25,now-self.last_time);self.last_time=now
        if self.current is not None and self.cases[self.current]['frames']:
            frames=self.cases[self.current]['frames']
            if self.playing:
                self.play_time=min(frames[-1]['time'], self.play_time+elapsed*float(self.rate.get()[:-1]))
                while int(self.cursor)+1<len(frames) and frames[int(self.cursor)+1]['time']<=self.play_time:
                    self.cursor=int(self.cursor)+1
            self.render_frame()
        self.root.after(50,self.poll)

    def run(self):
        self.root.mainloop()
