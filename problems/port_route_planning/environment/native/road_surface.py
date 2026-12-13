"""Road envelopes from native boundaries, filling gaps between sibling lanes.

Sweep cross sections along the road, rather than taking a global convex hull.
This preserves bends, tapers and missing longitudinal sections. Native lane
polygons remain available for areas without a monotone longitudinal axis.
"""
import math
import statistics


def lane_width(lane,geometry,default=3.5):
    left=geometry['laneBoundaryMap'].get(lane.get('leftBoundaryId'),{}).get('points') or []
    right=geometry['laneBoundaryMap'].get(lane.get('rightBoundaryId'),{}).get('points') or []
    if not left or not right:return default
    if math.hypot(left[0]['x']-right[-1]['x'],left[0]['y']-right[-1]['y'])<math.hypot(left[0]['x']-right[0]['x'],left[0]['y']-right[0]['y']):right=right[::-1]
    widths=[math.hypot(a['x']-b['x'],a['y']-b['y']) for a,b in ((left[0],right[0]),(left[-1],right[-1]))]
    value=statistics.median(widths)
    return value if 1.5<=value<=12. else default


def lane_strip(points,width):
    """Mitered ribbon around an authored virtual connector, not a route fit."""
    line=[]
    for p in points:
        xy=(p['x'],p['y'])
        if not line or math.dist(xy,line[-1])>1e-6:line.append(xy)
    if len(line)<2:return []
    normals=[]
    for a,b in zip(line,line[1:]):
        dx,dy=b[0]-a[0],b[1]-a[1];length=math.hypot(dx,dy);normals.append((-dy/length,dx/length))
    left=[];right=[]
    for i,(x,y) in enumerate(line):
        a=normals[max(0,i-1)];b=normals[min(len(normals)-1,i)]
        nx,ny=a[0]+b[0],a[1]+b[1];length=math.hypot(nx,ny)
        if length<1e-6:nx,ny=b
        else:nx/=length;ny/=length
        scale=min(width,width/2/max(.5,nx*b[0]+ny*b[1]))
        left.append((x+nx*scale,y+ny*scale));right.append((x-nx*scale,y-ny*scale))
    return left+right[::-1]


def boundary_envelopes(boundaries):
    """Return XY polygons between the outermost boundaries at each station.

    Boundary direction and vertex counts may differ. All vertices and boundary
    crossings become sweep events, so endpoints are not paired by array index
    or stretched over different road lengths. No roads are combined here.
    """
    lines=[];seen=set()
    for points in boundaries:
        xy=tuple((p['x'],p['y']) for p in points)
        if len(xy)<2:continue
        key=min(xy,xy[::-1])
        if key not in seen:seen.add(key);lines.append(xy)
    if len(lines)<2:return []
    reference=max(lines,key=lambda ps:math.dist(ps[0],ps[-1]))
    x0,y0=reference[0];dx=reference[-1][0]-x0;dy=reference[-1][1]-y0
    length=math.hypot(dx,dy)
    if length<1e-6:return []
    ux,uy=dx/length,dy/length;edges=[]
    for line in lines:
        points=[((x-x0)*ux+(y-y0)*uy,-(x-x0)*uy+(y-y0)*ux) for x,y in line]
        if points[-1][0]<points[0][0]:points.reverse()
        # A folded road needs a piecewise reference frame; never bridge its
        # arms by a global hull. The port's physical multi-lane roads are
        # longitudinally monotone; junctions retain their native geofences.
        if any(b[0]<a[0]-1e-6 for a,b in zip(points,points[1:])):return []
        for a,b in zip(points,points[1:]):
            if b[0]-a[0]<1e-8:continue
            slope=(b[1]-a[1])/(b[0]-a[0]);edges.append((a[0],b[0],slope,a[1]-slope*a[0]))
    stations=sorted({e[i] for e in edges for i in (0,1)})
    polygons=[];low=[];high=[]

    def finish():
        if len(low)>1:
            ring=low+high[::-1]
            area=sum(a[0]*b[1]-b[0]*a[1] for a,b in zip(ring,ring[1:]+ring[:1]))
            if abs(area)>1e-7:
                # Remove redundant points along straight boundary sections.
                reduced=[]
                for p in ring:
                    while len(reduced)>1:
                        a,b=reduced[-2:]
                        cross=(b[0]-a[0])*(p[1]-b[1])-(b[1]-a[1])*(p[0]-b[0])
                        if abs(cross)>1e-9:break
                        reduced.pop()
                    reduced.append(p)
                polygons.append([(x0+s*ux-t*uy,y0+s*uy+t*ux) for s,t in reduced])
        low.clear();high.clear()

    for start,end in zip(stations,stations[1:]):
        if end-start<1e-8:continue
        middle=(start+end)/2
        active=[e for e in edges if e[0]<=middle<=e[1]]
        if len(active)<2:finish();continue
        cuts={start,end}
        for i,a in enumerate(active):
            for b in active[i+1:]:
                if abs(a[2]-b[2])<1e-12:continue
                cross=(b[3]-a[3])/(a[2]-b[2])
                if start+1e-8<cross<end-1e-8:cuts.add(cross)
        ordered=sorted(cuts)
        for a,b in zip(ordered,ordered[1:]):
            lo0=min(e[2]*a+e[3] for e in active);hi0=max(e[2]*a+e[3] for e in active)
            lo1=min(e[2]*b+e[3] for e in active);hi1=max(e[2]*b+e[3] for e in active)
            if max(hi0-lo0,hi1-lo1)<1e-7:finish();continue
            if low and (abs(low[-1][0]-a)>1e-6 or abs(low[-1][1]-lo0)>1e-6 or abs(high[-1][1]-hi0)>1e-6):finish()
            if not low:low.append((a,lo0));high.append((a,hi0))
            low.append((b,lo1));high.append((b,hi1))
    finish()
    return polygons
