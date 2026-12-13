"""Optional array acceleration for the same clothoid quadrature/Jacobian.

NumPy is optional. No physics, road check or final certificate is bypassed.
"""
try:
    import numpy as np
except ImportError:
    np=None
from .geometry import QUADRATURE,wrap


def knot_states(q,start,target,unit,radius,samples=1,derivatives=True):
    n=len(q);ds=unit*q[-1];ks=[start[3]]+[x/radius for x in q[:-1]]+[target[3]]
    fractions=np.arange(1,samples+1,dtype=float)/samples
    f=np.array([p[0] for p in QUADRATURE]);weights=np.array([p[1] for p in QUADRATURE])
    reach=ds*fractions;dlength=unit*fractions
    b=.5*fractions[:,None]*f*f;a=f-b
    x,y,h=start[:3];jx=np.zeros(n);jy=jx.copy();jh=jx.copy();rows=[];ends=[]
    for i,(k0,k1) in enumerate(zip(ks,ks[1:])):
        turn=k0*a+k1*b;theta=h+reach[:,None]*turn;co=np.cos(theta);si=np.sin(theta)
        cx=co@weights;cy=si@weights
        xx=x+reach*cx;yy=y+reach*cy;hh=(h+reach*(k0*(1-.5*fractions)+k1*.5*fractions)+np.pi)%(2*np.pi)-np.pi
        if derivatives:
            dt=np.broadcast_to(jh,(samples,len(weights),n)).copy()
            dt[:,:,-1]+=dlength[:,None]*turn
            if i>0:dt[:,:,i-1]+=reach[:,None]*a/radius
            if i<n-1:dt[:,:,i]+=reach[:,None]*b/radius
            dx=jx[None,:]-reach[:,None]*np.einsum('sf,sfj,f->sj',si,dt,weights)
            dy=jy[None,:]+reach[:,None]*np.einsum('sf,sfj,f->sj',co,dt,weights)
            dx[:,-1]+=dlength*cx;dy[:,-1]+=dlength*cy
            dh=np.broadcast_to(jh,(samples,n)).copy()
            dh[:,-1]+=dlength*(k0*(1-.5*fractions)+k1*.5*fractions)
            if i>0:dh[:,i-1]+=reach*(1-.5*fractions)/radius
            if i<n-1:dh[:,i]+=reach*.5*fractions/radius
            local=[(float(xx[j]),float(yy[j]),float(hh[j]),dx[j].tolist(),dy[j].tolist(),dh[j].tolist()) for j in range(samples)]
            jx,jy,jh=dx[-1],dy[-1],dh[-1]
        else:local=[(float(xx[j]),float(yy[j]),float(hh[j]),(),(),()) for j in range(samples)]
        rows.extend(local);ends.append(local[-1]);x,y,h=local[-1][:3]
    return rows,ends
