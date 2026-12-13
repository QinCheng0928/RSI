"""Optional compiled positive membership proofs; scalar checks handle all misses."""
from collections import OrderedDict
from .numeric_fit import np
Polygon=None
if np is not None:
    try:
        from shapely import Polygon,union_all,contains_xy,prepare,covers,STRtree,points as make_points
    except ImportError:
        pass


def compile_surface(polygons):
    if Polygon is None or np is None:return None
    try:
        valid=[]
        for points in polygons:
            polygon=Polygon(points)
            # Ignoring an invalid polygon in this positive-only fast pass
            # cannot admit an illegal point; the original scalar check follows.
            if polygon.is_valid and not polygon.is_empty:valid.append(polygon)
        surface=union_all(valid);prepare(surface)
        return surface
    except Exception:
        # Acceleration is optional. Never bypass the scalar certificate.
        return None


def interior_mask(surface,poses):
    if surface is None:return None
    xy=np.asarray(poses,dtype=float)
    return contains_xy(surface,xy[:,0],xy[:,1])


class SurfaceIndex:
    """One immutable polygon tree, shared by every route-scoped query."""
    def __init__(self,polygons):
        self.keys=[];shapes=[]
        for key,coords in polygons:
            shape=Polygon(coords)
            if shape.is_valid and not shape.is_empty:self.keys.append(key);shapes.append(shape)
        self.shapes=np.asarray(shapes,dtype=object)
        prepare(self.shapes)
        self.tree=STRtree(shapes)
        self.area_masks=OrderedDict()

    def mask(self,poses,areas=None):
        xy=np.asarray(poses,dtype=float);result=np.zeros(len(xy),dtype=bool)
        points=make_points(xy[:,:2])
        pairs=self.tree.query(points)
        if pairs.shape[1]:
            rows,columns=pairs
            if areas is not None:
                key=frozenset(areas)
                allowed=self.area_masks.get(key)
                if allowed is None:
                    allowed=np.fromiter((area in key for area in self.keys),dtype=bool,count=len(self.keys))
                    self.area_masks[key]=allowed
                    if len(self.area_masks)>256:self.area_masks.popitem(last=False)
                else:self.area_masks.move_to_end(key)
                permitted=allowed[columns]
                rows,columns=rows[permitted],columns[permitted]
            if len(rows):
                inside=covers(self.shapes[columns],points[rows])
                result[rows[inside]]=True
        return result


def compile_index(polygons):
    if Polygon is None or np is None:return None
    try:return SurfaceIndex(polygons)
    except Exception:return None
