import collections
import heapq
import json
import math
from pathlib import Path
from .geometry import distance
from .road_surface import boundary_envelopes,lane_strip,lane_width
from .surface_queries import compile_surface,interior_mask,compile_index


class SpatialGrid:
    def __init__(self, size=40.):
        self.size=size; self.cells=collections.defaultdict(list)

    def add(self, key, x, y):
        self.cells[math.floor(x/self.size),math.floor(y/self.size)].append(key)

    def query(self,x,y,radius):
        for i in range(math.floor((x-radius)/self.size),math.floor((x+radius)/self.size)+1):
            for j in range(math.floor((y-radius)/self.size),math.floor((y+radius)/self.size)+1):
                yield from self.cells.get((i,j),())


def _polygon_contains(x,y,points):
    inside=False
    a,b=points[-1]
    for c,d in points:
        if (b>y)!=(d>y) and x<(c-a)*(y-b)/(d-b)+a:
            inside=not inside
        a,b=c,d
    return inside


def route_offset_scorer(points):
    """Compare execution references against their assigned route, in metres squared."""
    grid = SpatialGrid(15.)
    for (x,y),(end_x,end_y) in zip(points,points[1:]):
        dx,dy = end_x-x,end_y-y
        length_sq = dx*dx+dy*dy
        if length_sq < 1e-10:
            continue
        segment = (x,y,dx,dy,length_sq)
        for i in range(math.floor(min(x,end_x)/grid.size),math.floor(max(x,end_x)/grid.size)+1):
            for j in range(math.floor(min(y,end_y)/grid.size),math.floor(max(y,end_y)/grid.size)+1):
                grid.cells[i,j].append(segment)

    def score(path):
        offsets = []
        for x,y,_ in path.samples(1.):
            best = float('inf')
            # Repeat with a wider search only if the closest segment could
            # lie beyond the first search box.
            for radius in (8., 24., 80.):
                for px,py,dx,dy,length_sq in grid.query(x,y,radius):
                    t = max(0.,min(1.,((x-px)*dx+(y-py)*dy)/length_sq))
                    best = min(best,(x-px-t*dx)**2+(y-py-t*dy)**2)
                if best <= radius*radius:
                    break
            offsets.append(best)
        return max(offsets), sum(offsets)/len(offsets)

    return score


class RoadMap:
    SOLID_TYPES={'安全岛','圆形防撞桶','警示桩','消防栓','充电桩'}

    def __init__(self,path, sites_path=None, ignored_obstacle_subtypes=(),*,geometry_settings=None):
        self.source_path = Path(path).resolve()
        self.geometry_revision=0
        self.geometry_settings=dict(geometry_settings or {})
        with open(path,encoding='utf-8-sig') as f: self.raw=json.load(f)
        top=self.raw['topology']; geo=self.raw['geometry']
        self.lanes={k:v for k,v in top['laneMap'].items() if v.get('function')!='border'}
        self.lines={k:v['points'] for k,v in geo['centerLineMap'].items() if k in self.lanes and len(v.get('points',[]))>=2}
        self.lanes={k:v for k,v in self.lanes.items() if k in self.lines}
        # The native centreline is immutable. Route assembly visits its
        # vertices repeatedly for different vehicles and task endpoints.
        self.line_stations={}
        for lane,points in self.lines.items():
            station=[0.]
            for a,b in zip(points,points[1:]):
                station.append(station[-1]+math.hypot(b['x']-a['x'],b['y']-a['y']))
            self.line_stations[lane]=station
        self.road_members=collections.defaultdict(set)
        for k,lane in self.lanes.items():
            road_id=lane.get('roadId') or lane.get('road_id')
            self.road_members[road_id if road_id is not None else ('lane',k)].add(k)
        self.area_cache=collections.OrderedDict()
        self.successors={k:[n for n in v.get('successorLaneIds',[]) or [] if n in self.lanes] for k,v in self.lanes.items()}
        self.predecessors={k:[] for k in self.lanes}
        for k,vs in self.successors.items():
            for n in vs: self.predecessors[n].append(k)
        # Strongly connected core keeps random initial fleets out of isolated spurs.
        visited=set();order=[]
        for start in self.lanes:
            if start in visited:continue
            stack=[(start,False)]
            while stack:
                k,post=stack.pop()
                if post:order.append(k);continue
                if k in visited:continue
                visited.add(k);stack.append((k,True))
                stack.extend((n,False) for n in self.successors[k] if n not in visited)
        visited=set();self.main_component=set()
        for start in reversed(order):
            if start in visited:continue
            component=set();stack=[start];visited.add(start)
            while stack:
                k=stack.pop();component.add(k)
                for n in self.predecessors[k]:
                    if n not in visited:visited.add(n);stack.append(n)
            if len(component)>len(self.main_component):self.main_component=component
        self.index=SpatialGrid(35); self.sample_points=[]
        for k,pts in self.lines.items():
            for a,b in zip(pts,pts[1:]):
                n=max(1,math.ceil(math.hypot(b['x']-a['x'],b['y']-a['y'])/15))
                for i in range(n+1):
                    t=i/n; x=a['x']+(b['x']-a['x'])*t; y=a['y']+(b['y']-a['y'])*t
                    q=len(self.sample_points); self.sample_points.append((k,x,y)); self.index.add(q,x,y)
        self.drivable_index=SpatialGrid(20.)
        self.drivable_polygons={}
        self.lane_areas={}
        for k,lane in self.lanes.items():
            junction=lane.get('junctionId')
            if lane.get('virtual') and junction in geo['geoFenceMap']:
                fence=geo['geoFenceMap'][junction]
                key=('junction',junction)
                self._add_drivable_area(key,fence.get('polygon') or [])
            else:
                key=('lane',k)
                left=geo['laneBoundaryMap'].get(lane.get('leftBoundaryId'),{}).get('points') or []
                right=geo['laneBoundaryMap'].get(lane.get('rightBoundaryId'),{}).get('points') or []
                if left and right:
                    # Orient both surveyed boundaries in the same longitudinal direction.
                    if distance((left[0]['x'],left[0]['y']),(right[-1]['x'],right[-1]['y'])) < distance((left[0]['x'],left[0]['y']),(right[0]['x'],right[0]['y'])):
                        right=right[::-1]
                    self._add_drivable_area(key,left+right[::-1])
            if key in self.drivable_polygons:
                self.lane_areas[k]=key
        self.road_areas={}
        for rid,members in self.road_members.items():
            # Split/reverse children often share original, full-length bounds.
            # Use each native boundary once, without rewriting lane geometry.
            bids={self.lanes[k].get(side) for k in members
                  if not self.lanes[k].get('virtual')
                  for side in ('leftBoundaryId','rightBoundaryId')}
            boundaries=[geo['laneBoundaryMap'][bid].get('points') or []
                        for bid in sorted(b for b in bids if b in geo['laneBoundaryMap'])]
            # One original lane already has a complete native surface.
            pairs={(self.lanes[k].get('leftBoundaryId'),self.lanes[k].get('rightBoundaryId'))
                   for k in members if not self.lanes[k].get('virtual')}
            if len(pairs)<2:continue
            for i,polygon in enumerate(boundary_envelopes(boundaries)):
                key=('road',str(rid),i)
                self._add_drivable_area(key,[dict(x=x,y=y) for x,y in polygon])
                self.road_areas.setdefault(rid,set()).add(key)
        self.connection_area_keys=set();self.lane_extra_areas=collections.defaultdict(set)
        self.virtual_junction_areas=collections.defaultdict(set)
        default_width=self.geometry_settings.get('virtual_lane_width_m',3.5)
        if self.geometry_settings.get('virtual_corridors_enabled',True):
            for k,lane in self.lanes.items():
                if not lane.get('virtual'):continue
                polygon=lane_strip(self.lines[k],lane_width(lane,geo,default_width))
                if not polygon:continue
                key=('connector',k)
                self._add_drivable_area(key,[dict(x=x,y=y) for x,y in polygon])
                self.connection_area_keys.add(key);self.lane_extra_areas[k].add(key)
        # The two BRIDGE connectors of a VPB junction often fan out from one
        # endpoint. Their separate roadIds left a narrow triangular hole in
        # the route-scoped surface even though both native lanes are drivable.
        # Share the sibling strips and fill only a local fan with a common end.
        bridge_groups=collections.defaultdict(list)
        for k in self.lanes:
            if '-BRIDGE-fwd' in k:bridge_groups[k.rsplit('_',1)[0]].append(k)
        for group,members in bridge_groups.items():
            if len(members)!=2:continue
            a,b=(self.lines[k] for k in sorted(members))
            start_gap=math.hypot(a[0]['x']-b[0]['x'],a[0]['y']-b[0]['y'])
            end_gap=math.hypot(a[-1]['x']-b[-1]['x'],a[-1]['y']-b[-1]['y'])
            if not ((start_gap<=5. and end_gap<=32.) or (end_gap<=5. and start_gap<=32.)):
                continue
            key=('bridge_gap',group)
            polygon=[dict(x=p['x'],y=p['y']) for p in a+list(reversed(b))]
            self._add_drivable_area(key,polygon)
            if key not in self.drivable_polygons:continue
            self.connection_area_keys.add(key)
            siblings={k for k in self.lanes if k.startswith(group+'_') and '-BRIDGE-' in k}
            shared={key}|{('connector',k) for k in siblings if ('connector',k) in self.drivable_polygons}
            shared.update(self.lane_areas[k] for k in siblings if k in self.lane_areas)
            for k in siblings:self.lane_extra_areas[k].update(shared)
        max_gap=self.geometry_settings.get('connected_gap_max_m',5.)
        for k,successors in self.successors.items():
            for nxt in successors:
                a,b=self.lines[k][-1],self.lines[nxt][0]
                gap=math.hypot(a['x']-b['x'],a['y']-b['y'])
                if not .15<gap<=max_gap:continue
                width=min(lane_width(self.lanes[k],geo,default_width),lane_width(self.lanes[nxt],geo,default_width))
                polygon=lane_strip([a,b],width);key=('seam',k+' -> '+nxt)
                self._add_drivable_area(key,[dict(x=x,y=y) for x,y in polygon])
                self.connection_area_keys.add(key)
                self.lane_extra_areas[k].add(key);self.lane_extra_areas[nxt].add(key)
        for k,lane in self.lanes.items():
            if lane.get('virtual') and lane.get('junctionId'):
                junction=lane['junctionId']
                if k in self.lane_areas:self.virtual_junction_areas[junction].add(self.lane_areas[k])
                self.virtual_junction_areas[junction].update(self.lane_extra_areas[k])
        # The post-processed VPB cross passages form two continuous operating
        # strips. Fill the space between consecutive mapped passages once at
        # map load, rather than restricting drivers to each short connector.
        self.virtual_zone_areas={};self.virtual_zone_keys=set()
        rows=[]
        for k,lane in self.lanes.items():
            if k.startswith('VPB.') and '-VPB-fwd' in k:
                a,b=self.lines[k][0],self.lines[k][-1]
                rows.append(((a['y']+b['y'])/2,(a['x']+b['x'])/2,k))
        rows.sort(reverse=True)
        groups=[];group=[]
        for y,x,k in rows:
            if group and math.hypot(x-group[-1][1],y-group[-1][0])>self.geometry_settings.get('virtual_zone_max_gap_m',120.):
                groups.append(group);group=[]
            group.append((y,x,k))
        if group:groups.append(group)
        for i,group in enumerate(groups):
            if len(group)<2:continue
            middle=[dict(x=x,y=y) for y,x,_ in group]
            polygon=lane_strip(middle,self.geometry_settings.get('virtual_zone_width_m',18.))
            key=('virtual_zone',str(i))
            self._add_drivable_area(key,[dict(x=x,y=y) for x,y in polygon])
            self.virtual_zone_keys.add(key)
            for _,_,lane_id in group:
                road=self.lanes[lane_id].get('roadId')
                self.virtual_zone_areas[road]=key
        # A complete road surface often certifies a point immediately; retain
        # every native polygon for exact fallback queries at road ends.
        representatives={};self.area_representatives={};self.canonical_area_cache=collections.OrderedDict()
        self.surface_query_cache=collections.OrderedDict()
        self.drivable_index=SpatialGrid(20.)
        for key in sorted(self.drivable_polygons,key=lambda k:k[0]!='road'):
            polygon,box=self.drivable_polygons[key];shape=tuple(polygon)
            canonical=representatives.get(shape)
            if canonical is None:
                canonical=key;representatives[shape]=key;size=self.drivable_index.size
                for gx in range(math.floor(box[0]/size),math.floor(box[2]/size)+1):
                    for gy in range(math.floor(box[1]/size),math.floor(box[3]/size)+1):self.drivable_index.cells[gx,gy].append(key)
            self.area_representatives[key]=canonical
        self._surface_tree=compile_index([(k,self.drivable_polygons[k][0])
                                           for k in sorted(set(self.area_representatives.values()))])
        self._surface_tree_revision=self.geometry_revision
        self.route_cache=collections.OrderedDict()
        self.objects=self.raw.get('physicalObjectLayer',{}).get('physicalObjectMap',{})
        self.obstacles=[]; self.obstacle_index=SpatialGrid()
        active_types=self.SOLID_TYPES.difference(ignored_obstacle_subtypes)
        for oid,obj in self.objects.items():
            if obj.get('subType') not in active_types: continue
            poly=obj.get('polygon') or []; center=obj.get('center')
            if not poly and not center: continue
            xs=[p['x'] for p in poly] or [center['x']-.3,center['x']+.3]
            ys=[p['y'] for p in poly] or [center['y']-.3,center['y']+.3]
            # Minimum-area enclosing OBB prevents rotated rails becoming huge AABBs.
            candidates=[]
            xy=list(zip(xs,ys))
            for a,b in zip(xy,xy[1:]+xy[:1]):
                if distance(a,b)<.01: continue
                h=math.atan2(b[1]-a[1],b[0]-a[0]);co,si=math.cos(h),math.sin(h)
                us=[x*co+y*si for x,y in xy];vs=[-x*si+y*co for x,y in xy]
                u,v=(min(us)+max(us))/2,(min(vs)+max(vs))/2
                ll,ww=max(.3,max(us)-min(us)),max(.3,max(vs)-min(vs))
                candidates.append((ll*ww,(u*co-v*si,u*si+v*co,h,ll,ww)))
            box=min(candidates,key=lambda v:v[0])[1] if candidates else (xs[0],ys[0],0.,.6,.6)
            rec={'id':oid,'subtype':obj.get('subType'),'box':box}
            self.obstacles.append(rec)
            r=math.hypot(box[3],box[4])/2
            for i in range(math.floor((box[0]-r)/40),math.floor((box[0]+r)/40)+1):
                for j in range(math.floor((box[1]-r)/40),math.floor((box[1]+r)/40)+1):
                    self.obstacle_index.cells[i,j].append(len(self.obstacles)-1)
        self.sites={}
        for oid,obj in self.objects.items():
            if obj.get('subType')!='贝位': continue
            c=obj.get('center')
            if not c: continue
            lane,pose,gap=self.nearest(c['x'],c['y'])
            self.sites['bay:'+oid]={'id':'bay:'+oid,'kind':'yard','source_object_id':oid,
                'source':'map_bay','object_pose':c,'lane_id':lane,'pose':pose,'snap_distance_m':gap,
                'enabled':gap<=30}
        if sites_path:
            with open(sites_path,encoding='utf-8-sig') as f: custom=json.load(f)
            for site in custom['sites']:
                site=dict(site)
                if site['lane_id'] not in self.lanes: raise ValueError('Unknown site lane '+site['lane_id'])
                if 'pose' not in site: site['pose']=self.lane_pose(site['lane_id'],.5)
                site.setdefault('enabled',True); self.sites[site['id']]=site
        self.bounds=(min(p[1] for p in self.sample_points),min(p[2] for p in self.sample_points),
                     max(p[1] for p in self.sample_points),max(p[2] for p in self.sample_points))

    def _add_drivable_area(self,key,points):
        if key in self.drivable_polygons or len(points)<3:
            return
        self.geometry_revision+=1
        if hasattr(self,'surface_query_cache'):self.surface_query_cache.clear()
        if hasattr(self,'canonical_area_cache'):self.canonical_area_cache.clear()
        xy=[(p['x'],p['y']) for p in points]
        xs,ys=zip(*xy)
        margin=.1
        left,bottom,right,top=min(xs)-margin,min(ys)-margin,max(xs)+margin,max(ys)+margin
        self.drivable_polygons[key]=(xy,(left,bottom,right,top))
        size=self.drivable_index.size
        for i in range(math.floor(left/size),math.floor(right/size)+1):
            for j in range(math.floor(bottom/size),math.floor(top/size)+1):
                self.drivable_index.cells[i,j].append(key)

    def drivable_areas(self,lanes):
        # Navigation lane IDs remain unchanged. Include the complete road
        # envelope, not just disjoint native lane strips.
        key=frozenset(lanes)
        if key in self.area_cache:return self.area_cache[key]
        expanded=set();road_areas=set();junction_areas=set()
        for k in key:
            if k not in self.lanes:continue
            lane=self.lanes[k];rid=lane.get('roadId') or lane.get('road_id')
            rid=rid if rid is not None else ('lane',k)
            expanded.update(self.road_members[rid]);road_areas.update(self.road_areas.get(rid,()))
            if rid in self.virtual_zone_areas:
                road_areas.add(self.virtual_zone_areas[rid])
            if lane.get('virtual') and lane.get('junctionId'):
                junction_areas.update(self.virtual_junction_areas.get(lane['junctionId'],()))
        extras=set().union(*(self.lane_extra_areas[k] for k in expanded)) if expanded else set()
        result=frozenset({self.lane_areas[k] for k in expanded if k in self.lane_areas}|road_areas|extras|junction_areas)
        self.area_cache[key]=result
        if len(self.area_cache)>256:self.area_cache.popitem(last=False)
        return result

    def execution_on_road(self,x,y,areas=None):
        """Execution policy; on_road remains an unconditional geometry query."""
        return (not getattr(self,'road_space_constraints_enabled',True) or
                self.on_road(x,y,areas))

    def execution_first_off_road(self,path,lanes=()):
        if not getattr(self,'road_space_constraints_enabled',True):return None
        outside=self.first_off_road(path,lanes)
        if outside is not None:
            from .road_rejections import reject_path
            reject_path(self,path,lanes,outside)
        return outside

    def canonical_areas(self,areas):
        """Merge identical geometry aliases without broadening allowed roads."""
        key=frozenset(areas)
        if key not in self.canonical_area_cache:
            result=frozenset(self.area_representatives.get(k,k) for k in key)
            self.canonical_area_cache[key]=result;self.canonical_area_cache[result]=result
            while len(self.canonical_area_cache)>256:self.canonical_area_cache.popitem(last=False)
        return self.canonical_area_cache[key]

    def on_road(self,x,y,areas=None):
        if areas is not None:areas=self.canonical_areas(areas)
        size=self.drivable_index.size
        nearby=self.drivable_index.cells.get((math.floor(x/size),math.floor(y/size)),())
        for key in nearby:
            if areas is not None and key not in areas:
                continue
            polygon,(left,bottom,right,top)=self.drivable_polygons[key]
            if not (left<=x<=right and bottom<=y<=top):
                continue
            if len(polygon)>32:
                # Each horizontal ray can only cross edges within its y strip.
                # Index both endpoints plus the original 10 cm boundary tolerance.
                strips=getattr(self,'_polygon_strips',None)
                if strips is None:strips=self._polygon_strips={}
                entry=strips.get(key)
                if entry is None or entry[0] is not polygon:
                    rows=collections.defaultdict(list)
                    for a,b in zip(polygon,polygon[1:]+polygon[:1]):
                        lower=math.floor((min(a[1],b[1])-.1)/4.)
                        upper=math.floor((max(a[1],b[1])+.1)/4.)
                        for row in range(lower,upper+1):rows[row].append((a,b))
                    entry=strips[key]=(polygon,rows)
                edges=entry[1].get(math.floor(y/4.),())
                inside=False
                for (a,b),(c,d) in edges:
                    if (b>y)!=(d>y) and x<(c-a)*(y-b)/(d-b)+a:inside=not inside
                if inside:return True
            else:
                if _polygon_contains(x,y,polygon):return True
                edges=zip(polygon,polygon[1:]+polygon[:1])
            for (a,b),(c,d) in edges:
                dx,dy=c-a,d-b
                span=dx*dx+dy*dy
                if not span:
                    continue
                t=max(0.,min(1.,((x-a)*dx+(y-b)*dy)/span))
                if (x-a-t*dx)**2+(y-b-t*dy)**2<=.1**2:
                    return True
        return False

    def first_off_road(self,path,lanes=()):
        if not self.drivable_polygons:
            return None
        areas=self.canonical_areas(self.drivable_areas(lanes)) if lanes else None
        stations=[];begin=0.
        for segment in path.segments:
            spacing=.2 if max(abs(segment.curvature),abs(segment.end_curvature))>.005 else .5
            count=max(1,math.ceil(segment.length/spacing))
            for i in range(count+1):
                stations.append(begin+segment.length*i/count)
            begin+=segment.length
        poses=path.poses(stations)
        return self.first_point_off_road(poses,areas)

    def first_point_off_road(self,poses,areas=None):
        areas=self.canonical_areas(areas) if areas is not None else None
        accelerated=getattr(self.on_road,'__func__',None) is RoadMap.on_road
        stamp=getattr(self,'geometry_revision',0)
        if accelerated and getattr(self,'_surface_tree_revision',None)!=stamp:
            keys=sorted(set(self.area_representatives.values()))
            self._surface_tree=compile_index([(k,self.drivable_polygons[k][0]) for k in keys])
            self._surface_tree_revision=stamp
        tree=getattr(self,'_surface_tree',None) if accelerated else None
        mask=tree.mask(poses,areas) if tree is not None else None
        for i,(x,y,_) in enumerate(poses):
            if mask is not None and mask[i]:continue
            if not self.on_road(x,y,areas):return x,y
        return None

    def lane_pose(self,k,fraction=0.):
        pts=self.lines[k]; lengths=[0.]
        for a,b in zip(pts,pts[1:]): lengths.append(lengths[-1]+math.hypot(b['x']-a['x'],b['y']-a['y']))
        target=lengths[-1]*fraction
        for i in range(1,len(pts)):
            if lengths[i]>=target:
                a,b=pts[i-1:i+1]; t=(target-lengths[i-1])/max(1e-8,lengths[i]-lengths[i-1])
                return {'x':a['x']+t*(b['x']-a['x']),'y':a['y']+t*(b['y']-a['y']),
                        'heading':math.atan2(b['y']-a['y'],b['x']-a['x'])}
        raise ValueError('Degenerate lane '+k)

    def nearest(self,x,y):
        candidates=set()
        for radius in (40,120,500,5000):
            for q in self.index.query(x,y,radius): candidates.add(self.sample_points[q][0])
            if candidates: break
        best=(float('inf'),None,None)
        # Equal-distance overlapping centre lines must resolve identically
        # across Python hash seeds, or native bay task pools change per run.
        for k in sorted(candidates):
            for a,b in zip(self.lines[k],self.lines[k][1:]):
                dx,dy=b['x']-a['x'],b['y']-a['y']; den=dx*dx+dy*dy
                t=max(0.,min(1.,((x-a['x'])*dx+(y-a['y'])*dy)/den)) if den else 0
                px,py=a['x']+t*dx,a['y']+t*dy; gap=math.hypot(x-px,y-py)
                if gap<best[0]: best=(gap,k,{'x':px,'y':py,'heading':math.atan2(dy,dx)})
        return best[1],best[2],best[0]

    def route(self,start,end,penalties=None,allow_reverse=False,blocked=()):
        key=(start,end)
        if not penalties and not allow_reverse and not blocked and key in self.route_cache: return list(self.route_cache[key])
        queue=[(0.,start)]; costs={start:0.}; prev={}
        while queue:
            cost,k=heapq.heappop(queue)
            if cost>costs[k]: continue
            if k==end: break
            ns=self.successors[k]+(self.predecessors[k] if allow_reverse else [])
            for n in ns:
                if n in blocked: continue
                c=cost+max(1.,self.lanes[n].get('length') or 1.)*(1+(penalties or {}).get(n,0.))
                if allow_reverse and n not in self.successors[k]: c+=100
                if c<costs.get(n,float('inf')):
                    costs[n]=c; prev[n]=k; heapq.heappush(queue,(c,n))
        if end not in costs: raise ValueError('No directed route: '+start+' -> '+end)
        route=[end]
        while route[-1]!=start: route.append(prev[route[-1]])
        route.reverse()
        if not penalties and not allow_reverse and not blocked:
            self.route_cache[key]=tuple(route)
            if len(self.route_cache)>2048: self.route_cache.popitem(last=False)
        return route

    def route_points(self,route,start,end):
        def station(pts,stations,p):
            best=(float('inf'),0.)
            for i,(a,b) in enumerate(zip(pts,pts[1:])):
                dx,dy=b['x']-a['x'],b['y']-a['y']; length=math.hypot(dx,dy)
                t=max(0.,min(1.,((p['x']-a['x'])*dx+(p['y']-a['y'])*dy)/max(1e-9,length*length)))
                gap=math.hypot(p['x']-a['x']-t*dx,p['y']-a['y']-t*dy)
                if gap<best[0]: best=(gap,stations[i]+t*length)
            return best[1]
        points=[(start['x'],start['y'])]
        for index,k in enumerate(route):
            pts=self.lines[k];stations=self.line_stations[k]
            lo=station(pts,stations,start) if index==0 else -1
            hi=station(pts,stations,end) if index==len(route)-1 else float('inf')
            if hi<lo-.1: raise ValueError('Goal lies behind current station; directed cycle required')
            for j,p in enumerate(pts):
                if lo+.01<stations[j]<hi-.01: points.append((p['x'],p['y']))
        points.append((end['x'],end['y']))
        return points

    def directed_cycle(self,start,penalties=None,blocked=()):
        """Reach an earlier station of the same lane without reversing it."""
        options=[]
        for successor in self.successors[start]:
            if successor==start or successor in blocked:continue
            try:tail=self.route(successor,start,penalties,blocked=blocked)
            except ValueError:continue
            route=[start]+tail
            options.append((sum(self.lanes[k].get('length') or 1. for k in route[1:]),tuple(route)))
        if not options:raise ValueError('No directed cycle to earlier lane station')
        return list(min(options)[1])

    def summary(self):
        return {'roads':len(self.raw['topology']['roadList']),'lanes':len(self.lanes),
                'junctions':len(self.raw['topology']['junctionMap']), 'boundaries':len(self.raw['geometry']['laneBoundaryMap']),
                'bays':sum(s['source']=='map_bay' for s in self.sites.values()),
                'solid_obstacles':len(self.obstacles),'bounds':self.bounds,
                'coordinate_system':'local map metres; do NOT add UTM offset to these coordinates'}
