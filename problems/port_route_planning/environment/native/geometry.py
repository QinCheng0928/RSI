"""Forward Dubins paths and radius-constrained fillets with optional curvature ramps."""
import bisect
import math
from dataclasses import dataclass

TAU = 2 * math.pi

# Eight-point Gauss-Legendre rule mapped to [0, 1].
QUADRATURE = (
    (.0198550717512319, .0506142681451881), (.101666761293187, .111190517226687),
    (.237233795041836, .156853322938944), (.408282678752175, .181341891689181),
    (.591717321247825, .181341891689181), (.762766204958164, .156853322938944),
    (.898333238706813, .111190517226687), (.980144928248768, .0506142681451881),
)


def wrap(a):
    return (a + math.pi) % TAU - math.pi


def distance(a, b):
    return math.hypot(a[0]-b[0], a[1]-b[1])


@dataclass(frozen=True)
class Segment:
    x: float
    y: float
    h: float
    length: float
    curvature: float = 0.0
    lane_id: str = ''
    curvature_rate: float = 0.0

    def curvature_at(self, s):
        if not self.curvature_rate:
            return self.curvature
        return self.curvature + self.curvature_rate * max(0., min(s, self.length))

    @property
    def end_curvature(self):
        return self.curvature_at(self.length)

    def pose(self, s):
        s = max(0., min(s, self.length))
        k = self.curvature
        if self.curvature_rate:
            dx = dy = 0.
            for fraction, weight in QUADRATURE:
                u = s * fraction
                h = self.h + u * (k + .5 * self.curvature_rate * u)
                dx += weight * math.cos(h)
                dy += weight * math.sin(h)
            return (self.x + s * dx, self.y + s * dy,
                    wrap(self.h + s * (k + .5 * self.curvature_rate * s)))
        if k == 0.:
            return self.x+s*math.cos(self.h), self.y+s*math.sin(self.h), self.h
        half=k*s/2;scale=math.sin(half)/half if abs(half)>1e-6 else 1-half*half/6
        mid=self.h+half
        return self.x+s*scale*math.cos(mid),self.y+s*scale*math.sin(mid),wrap(self.h+2*half)


class Path:
    def __init__(self, segments):
        self.segments = [s for s in segments if s.length > 1e-7]
        if not self.segments:
            raise ValueError('Empty trajectory')
        self.ends = []
        total = 0.
        for seg in self.segments:
            total += seg.length
            self.ends.append(total)
        self.length = total
        self.road_checked = False
        self.road_areas = None
        self.has_curvature_ramps = any(seg.curvature_rate for seg in self.segments)
        self.has_curvature_jumps = any(abs(a.end_curvature-b.curvature)>1e-7
                                      for a,b in zip(self.segments,self.segments[1:]))

    def __getstate__(self):
        # Certificates contain a process-local map/function identity. Sending
        # them would serialize the complete map and cannot prove anything in
        # the receiving process. Geometry and public execution metadata stay.
        return {key:value for key,value in vars(self).items()
                if key not in ('_road_certificate','local_alternatives')}

    def at(self, s):
        i = min(bisect.bisect_right(self.ends, max(0., s)), len(self.segments)-1)
        start = self.ends[i-1] if i else 0.
        seg = self.segments[i]
        return (*seg.pose(s-start), seg.curvature_at(s-start), seg.lane_id, i)

    def samples(self, spacing=2.):
        n = max(1, math.ceil(self.length/spacing))
        return self.poses([self.length*i/n for i in range(n+1)])

    def poses(self,stations):
        """Exact pose queries, batched by parametric curve when available."""
        result=[None]*len(stations);groups={};native=[]
        for at,s in enumerate(stations):
            i=min(bisect.bisect_right(self.ends,max(0.,s)),len(self.segments)-1)
            start=self.ends[i-1] if i else 0.;seg=self.segments[i];local=max(0.,min(seg.length,s-start))
            curve=getattr(seg,'curve',None)
            if curve is not None and hasattr(curve,'at_many'):
                groups.setdefault(curve,[]).append((at,seg.start+local))
            elif type(seg) is Segment:native.append((at,seg,local))
            else:result[at]=seg.pose(local)
        from .numeric_fit import np
        if np is not None and len(native)>=16:
            rows=np.asarray([(s.x,s.y,s.h,s.curvature,s.curvature_rate,u) for _,s,u in native])
            x,y,h,k,rate,length=rows.T
            fractions=np.asarray([p[0] for p in QUADRATURE]);weights=np.asarray([p[1] for p in QUADRATURE])
            u=length[:,None]*fractions
            angles=h[:,None]+u*(k[:,None]+.5*rate[:,None]*u)
            xx=x+length*(np.cos(angles)@weights);yy=y+length*(np.sin(angles)@weights)
            hh=(h+length*(k+.5*rate*length)+np.pi)%(2*np.pi)-np.pi
            circle=rate==0.
            half=k[circle]*length[circle]/2;scale=np.sinc(half/np.pi)
            xx[circle]=x[circle]+length[circle]*scale*np.cos(h[circle]+half)
            yy[circle]=y[circle]+length[circle]*scale*np.sin(h[circle]+half)
            straight=circle&(k==0.);hh[straight]=h[straight]
            for (at,_,_),a,b,c in zip(native,xx,yy,hh):result[at]=(float(a),float(b),float(c))
        else:
            for at,seg,local in native:result[at]=seg.pose(local)
        for curve,items in groups.items():
            for (at,_),pose in zip(items,curve.at_many([s for _,s in items])):result[at]=tuple(pose[:3])
        return result

    def section(self,start,end):
        pieces=[];start=max(0.,start);end=min(end,self.length)
        for i,seg in enumerate(self.segments):
            begin=self.ends[i-1] if i else 0.
            lo,hi=max(start,begin),min(end,self.ends[i])
            if hi>lo+1e-8:
                if hasattr(seg,'slice'):
                    pieces.append(seg.slice(lo-begin,hi-begin))
                else:
                    pieces.append(Segment(*seg.pose(lo-begin), hi-lo, seg.curvature_at(lo-begin),
                                          seg.lane_id, seg.curvature_rate))
        return pieces


def dubins(start, end, radius, lane_id=''):
    """Shortest feasible member of all six forward Dubins families."""
    x, y, h = start
    ex, ey, eh = end
    theta = math.atan2(ey-y, ex-x)
    a, b = (h-theta) % TAU, (eh-theta) % TAU
    d = math.hypot(ex-x, ey-y)/radius
    sa, sb, ca, cb = math.sin(a), math.sin(b), math.cos(a), math.cos(b)
    cab = math.cos(a-b)
    options = []
    def add(word, t, p, q): options.append((t+p+q, word, (t,p,q)))
    p2 = 2+d*d-2*cab+2*d*(sa-sb)
    if p2 >= 0:
        t = math.atan2(cb-ca, d+sa-sb)
        add('LSL', (-a+t)%TAU, math.sqrt(p2), (b-t)%TAU)
    p2 = 2+d*d-2*cab+2*d*(sb-sa)
    if p2 >= 0:
        t = math.atan2(ca-cb, d-sa+sb)
        add('RSR', (a-t)%TAU, math.sqrt(p2), (-b+t)%TAU)
    p2 = -2+d*d+2*cab+2*d*(sa+sb)
    if p2 >= 0:
        p = math.sqrt(p2); t = math.atan2(-ca-cb,d+sa+sb)-math.atan2(-2,p)
        add('LSR', (-a+t)%TAU, p, (-b+t)%TAU)
    p2 = d*d-2+2*cab-2*d*(sa+sb)
    if p2 >= 0:
        p = math.sqrt(p2); t = math.atan2(ca+cb,d-sa-sb)-math.atan2(2,p)
        add('RSL', (a-t)%TAU, p, (b-t)%TAU)
    z = (6-d*d+2*cab+2*d*(sa-sb))/8
    if abs(z) <= 1:
        p = (TAU-math.acos(z))%TAU
        t = (a-math.atan2(ca-cb,d-sa+sb)+p/2)%TAU
        add('RLR', t, p, (a-b-t+p)%TAU)
    z = (6-d*d+2*cab+2*d*(-sa+sb))/8
    if abs(z) <= 1:
        p = (TAU-math.acos(z))%TAU
        t = (-a-math.atan2(ca-cb,d+sa-sb)+p/2)%TAU
        add('LRL', t, p, (b-a-t+p)%TAU)
    _, word, amounts = min(options)
    segments=[]
    for c, amount in zip(word, amounts):
        seg=Segment(x,y,h,amount*radius,{'S':0.,'L':1/radius,'R':-1/radius}[c],lane_id)
        segments.append(seg); x,y,h=seg.pose(seg.length)
    path=Path(segments)
    if distance(path.at(path.length),(ex,ey)) > 1e-5 or abs(wrap(path.at(path.length)[2]-eh)) > 1e-5:
        raise ValueError('Dubins endpoint validation failed')
    return path


def simplify(points, tolerance=.15):
    if len(points)<3: return points
    a,b=points[0],points[-1]; dx,dy=b[0]-a[0],b[1]-a[1]; den=dx*dx+dy*dy
    best,idx=0,0
    for i,p in enumerate(points[1:-1],1):
        t=max(0.,min(1.,((p[0]-a[0])*dx+(p[1]-a[1])*dy)/den)) if den else 0.
        e=math.hypot(p[0]-a[0]-t*dx,p[1]-a[1]-t*dy)
        if e>best: best,idx=e,i
    return simplify(points[:idx+1],tolerance)[:-1]+simplify(points[idx:],tolerance) if best>tolerance else [a,b]


def _turning_segments(x, y, heading, angle, radius, curvature_rate, lane_id=''):
    """Make a symmetric fillet with linear curvature ramps when requested."""
    peak = math.copysign(1/radius, angle)
    if curvature_rate:
        # Small centreline heading corrections need very little steering.
        # Spread them over more distance so they do not behave like sharp bends.
        curvature_rate *= max(.15,min(1.,abs(angle)/.02))
        peak = math.copysign(min(abs(peak), math.sqrt(abs(angle)*curvature_rate)), angle)
        ramp_length = abs(peak)/curvature_rate
        entry = Segment(x, y, heading, ramp_length, lane_id=lane_id, curvature_rate=peak/ramp_length)
        plateau = Segment(*entry.pose(ramp_length), max(0., angle/peak-ramp_length), peak, lane_id)
        exit = Segment(*plateau.pose(plateau.length), ramp_length, peak, lane_id, curvature_rate=-peak/ramp_length)
        return [entry, plateau, exit]
    return [Segment(x, y, heading, angle/peak, peak, lane_id)]


def _smooth_three_turns(raw,radius,curvature_rate):
    segments=raw.segments
    if len(segments)!=3:
        return None
    start=raw.at(0)[:3]
    end=raw.at(raw.length)[:3]
    angles=[seg.curvature*seg.length for seg in segments]
    total=sum(angles)

    def evaluate(first,second):
        values=(first,second,total-first-second)
        if any(value*original<=0. for value,original in zip(values,angles)):
            return None
        pieces=[]
        pose=start
        for angle in values:
            turn=_turning_segments(*pose,angle,radius,curvature_rate,segments[0].lane_id)
            pieces.extend(turn)
            pose=turn[-1].pose(turn[-1].length)
        return (pose[0]-end[0],pose[1]-end[1]),pieces

    first,second=angles[:2]
    for _ in range(18):
        result=evaluate(first,second)
        if result is None:
            return None
        (x,y),pieces=result
        if math.hypot(x,y)<1e-6:
            path=Path(pieces)
            return path if path.length<raw.length*1.4+5. else None
        epsilon=1e-5
        a=evaluate(first+epsilon,second)
        b=evaluate(first,second+epsilon)
        if a is None or b is None:
            return None
        ax,ay=(a[0][0]-x)/epsilon,(a[0][1]-y)/epsilon
        bx,by=(b[0][0]-x)/epsilon,(b[0][1]-y)/epsilon
        det=ax*by-ay*bx
        if abs(det)<1e-8:
            return None
        da,db=(x*by-y*bx)/det,(ax*y-ay*x)/det
        scale=min(1.,.5/max(abs(da),abs(db),1e-10))
        first-=scale*da
        second-=scale*db
    return None


def smooth_dubins(raw, radius, curvature_rate):
    """Replace CSC or CCC Dubins turns with continuous-curvature spans."""
    segments=raw.segments
    if not any(segment.curvature for segment in segments):
        return raw
    line=next((i for i,segment in enumerate(segments) if not segment.curvature),None)
    if line is None:
        return _smooth_three_turns(raw,radius,curvature_rate)
    start=raw.at(0)[:3]
    end=raw.at(raw.length)[:3]
    total=sum(segment.curvature*segment.length for segment in segments)
    initial=sum(segment.curvature*segment.length for segment in segments[:line])
    lane=segments[0].lane_id

    def turns(x,y,heading,angle):
        return _turning_segments(x,y,heading,angle,radius,curvature_rate,lane) if abs(angle)>1e-10 else []

    def evaluate(angle):
        first=turns(*start,angle)
        x,y,heading=first[-1].pose(first[-1].length) if first else start
        last=turns(x,y,heading,total-angle)
        ex,ey,_=last[-1].pose(last[-1].length) if last else (x,y,heading)
        ux,uy=math.cos(heading),math.sin(heading)
        dx,dy=end[0]-ex,end[1]-ey
        return ux*dy-uy*dx, ux*dx+uy*dy, first, (x,y,heading)

    angle=initial
    for _ in range(14):
        error,length,first,(x,y,heading)=evaluate(angle)
        if abs(error)<1e-7:
            if length < -1e-7:
                return None
            straight=Segment(x,y,heading,max(0.,length),lane_id=lane)
            last=turns(*straight.pose(straight.length),total-angle)
            path=Path(first+[straight]+last)
            actual=path.at(path.length)
            if (path.length<=raw.length+max(5.,raw.length*.25)
                    and distance(actual,end)<=1e-5 and abs(wrap(actual[2]-end[2]))<=1e-5):
                return path
            return None
        step=1e-5
        slope=(evaluate(angle+step)[0]-error)/step
        if abs(slope)<1e-7:
            break
        angle-=max(-.4,min(.4,error/slope))
        if abs(angle-initial)>.9:
            break
    return None


def curvature_connection(start,end,length,radius,*,weights=(.25,.25,.25,.25)):
    """Match two poses/curvatures with four optionally unequal curvature spans."""
    steps=tuple(length*w for w in weights)
    if len(steps)!=4 or min(steps)<=1e-6 or abs(sum(weights)-1.)>1e-8:
        return None
    heading_change=wrap(end[2]-start[2])
    k0,k4=start[3],end[3]
    q1=(3*k0+k4)/4
    q3=(k0+3*k4)/4

    # The middle knot enforces the endpoint heading. Differentiate that
    # constraint and the same eight-point quadrature in one endpoint pass,
    # instead of integrating three nearby curves per Newton iteration.
    middle_first=-(steps[0]+steps[1])/(steps[1]+steps[2])
    middle_third=-(steps[2]+steps[3])/(steps[1]+steps[2])

    def evaluate(first,third):
        middle=(2*heading_change-steps[0]*k0-steps[3]*k4
            -(steps[0]+steps[1])*first-(steps[2]+steps[3])*third)/(steps[1]+steps[2])
        knots=(k0,first,middle,third,k4)
        derivatives=((0.,0.),(1.,0.),(middle_first,middle_third),(0.,1.),(0.,0.))
        x,y,h=start[:3]
        jx1=jy1=jh1=jx3=jy3=jh3=0.
        for a,b,da,db,ds in zip(knots,knots[1:],derivatives,derivatives[1:],steps):
            dx=dy=dx1=dy1=dx3=dy3=0.
            for fraction,weight in QUADRATURE:
                u=ds*fraction
                angle=h+u*(a+.5*(b-a)*fraction)
                co,si=math.cos(angle),math.sin(angle)
                dx+=weight*co;dy+=weight*si
                turn1=jh1+u*(da[0]+.5*(db[0]-da[0])*fraction)
                turn3=jh3+u*(da[1]+.5*(db[1]-da[1])*fraction)
                dx1-=weight*si*turn1;dy1+=weight*co*turn1
                dx3-=weight*si*turn3;dy3+=weight*co*turn3
            x+=ds*dx;y+=ds*dy
            jx1+=ds*dx1;jy1+=ds*dy1;jx3+=ds*dx3;jy3+=ds*dy3
            h=wrap(h+.5*ds*(a+b))
            jh1+=.5*ds*(da[0]+db[0]);jh3+=.5*ds*(da[1]+db[1])
        return (x-end[0],y-end[1]),(jx1,jy1,jx3,jy3),knots

    for _ in range(18):
        (x,y),(ax,ay,bx,by),knots=evaluate(q1,q3)
        if math.hypot(x,y)<1e-6:
            if max(abs(k) for k in knots)>1/radius+1e-8:
                return None
            pieces=[];px,py,ph=start[:3]
            for a,b,ds in zip(knots,knots[1:],steps):
                seg=Segment(px,py,ph,ds,a,curvature_rate=(b-a)/ds)
                pieces.append(seg)
                px,py,ph=seg.pose(ds)
            return Path(pieces)
        det=ax*by-ay*bx
        if abs(det)<1e-8:
            return None
        da,db=(x*by-y*bx)/det,(ax*y-ay*x)/det
        scale=min(1.,.1/max(abs(da),abs(db),1e-10))
        q1-=scale*da
        q3-=scale*db
    return None


def fillet_path(points, radius, lane_ids=None, smooth=False, curvature_rate=0., endpoint_headings=None, max_ramp_scale=1):
    """Replace polyline corners with tangent, radius-constrained fillets."""
    pts=[]
    for p in points:
        if not pts or distance(p,pts[-1])>.5: pts.append(tuple(p[:2]))
    pts=simplify(pts,.6)
    if len(pts)<2: raise ValueError('At least two distinct path points required')
    anchors = set()
    if endpoint_headings is not None:
        # Preserve endpoint tangents even when the lane polyline's first or last
        # chord does not have the same heading as the vehicle or work point.
        start, end = pts[0], pts[-1]
        start_chord = math.atan2(pts[1][1]-start[1], pts[1][0]-start[0])
        end_chord = math.atan2(end[1]-pts[-2][1], end[0]-pts[-2][0])
        start_h, end_h = endpoint_headings
        start_length = min(12., distance(start,pts[1])/3)
        end_length = min(12., distance(pts[-2],end)/3)
        if abs(wrap(start_chord-start_h))>1e-6:
            anchor = (start[0]+start_length*math.cos(start_h), start[1]+start_length*math.sin(start_h))
            pts.insert(1,anchor)
            anchors.add(anchor)
        if abs(wrap(end_chord-end_h))>1e-6:
            anchor = (end[0]-end_length*math.cos(end_h), end[1]-end_length*math.sin(end_h))
            pts.insert(len(pts)-1,anchor)
            anchors.add(anchor)
    rates = [curvature_rate]*len(pts)
    trim_cache = {}
    while True:
        trims=[0.]*len(pts); turns=[0.]*len(pts)
        circular_trims=[0.]*len(pts)
        for i in range(1,len(pts)-1):
            a,b,c=pts[i-1:i+2]
            angle=wrap(math.atan2(c[1]-b[1],c[0]-b[0])-math.atan2(b[1]-a[1],b[0]-a[0]))
            if abs(angle)>3.10: raise ValueError('Route contains a discontinuous U-turn')
            if abs(angle)>(1e-8 if curvature_rate else .001):
                turns[i]=angle
                circular_trims[i]=radius*math.tan(abs(angle)/2)
                if rates[i]:
                    key = (angle, rates[i])
                    if key not in trim_cache:
                        final = _turning_segments(0., 0., 0., angle, radius, rates[i])[-1]
                        chord = math.hypot(*final.pose(final.length)[:2])
                        trim_cache[key] = chord/(2*math.cos(angle/2))
                    trims[i] = trim_cache[key]
                else:
                    trims[i]=circular_trims[i]
        bad=next((i for i in range(len(pts)-1) if trims[i]+trims[i+1]>distance(pts[i],pts[i+1])-.001),None)
        if bad is None: break
        if not smooth or len(pts)<=2: raise ValueError('Route curvature exceeds vehicle minimum radius; planner must smooth/replan')
        available=distance(pts[bad],pts[bad+1])-.001
        if max_ramp_scale>1 and curvature_rate and circular_trims[bad]+circular_trims[bad+1]<available:
            # Fit the transition into the map geometry before removing waypoints.
            # Shorter ramps are driven more slowly by the steering-rate envelope.
            candidates=[j for j in (bad,bad+1) if turns[j] and rates[j]<max_ramp_scale*curvature_rate]
            if candidates:
                j=max(candidates,key=lambda j: trims[j]-circular_trims[j])
                rates[j]*=2
                continue
        # Remove one dense corner sample, preserving both endpoint poses.
        candidates=[j for j in (bad,bad+1) if 0<j<len(pts)-1 and pts[j] not in anchors]
        if not candidates: raise ValueError('No feasible radius-constrained smoothing')
        j=min(candidates,key=lambda j: distance(pts[j-1],pts[j])+distance(pts[j],pts[j+1])-distance(pts[j-1],pts[j+1]))
        pts.pop(j); rates.pop(j)
    segments=[]; x,y=pts[0]
    for i in range(1,len(pts)):
        a,b=pts[i-1:i+1]; h=math.atan2(b[1]-a[1],b[0]-a[0])
        end=(b[0]-trims[i]*math.cos(h),b[1]-trims[i]*math.sin(h))
        seg=Segment(x,y,h,distance((x,y),end),0.,'')
        segments.append(seg); x,y,_=seg.pose(seg.length)
        if turns[i]:
            segments.extend(_turning_segments(x,y,h,turns[i],radius,rates[i]))
            seg=segments[-1]; x,y,_=seg.pose(seg.length)
    return Path(segments)


def boxes_overlap(a, b, margin=0.):
    """SAT for oriented rectangles (x,y,heading,length,width)."""
    dx,dy=b[0]-a[0],b[1]-a[1]
    radius=(a[3]+a[4]+b[3]+b[4])/2+4*margin
    if dx*dx+dy*dy>radius*radius: return False
    axes=[(math.cos(a[2]),math.sin(a[2])),(-math.sin(a[2]),math.cos(a[2])),
          (math.cos(b[2]),math.sin(b[2])),(-math.sin(b[2]),math.cos(b[2]))]
    au,av,bu,bv=axes
    for ux,uy in axes:
        ra=(a[3]/2+margin)*abs(ux*au[0]+uy*au[1])+(a[4]/2+margin)*abs(ux*av[0]+uy*av[1])
        rb=(b[3]/2+margin)*abs(ux*bu[0]+uy*bu[1])+(b[4]/2+margin)*abs(ux*bv[0]+uy*bv[1])
        if abs(dx*ux+dy*uy)>ra+rb: return False
    return True

