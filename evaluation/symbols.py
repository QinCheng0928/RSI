"""Presentation helpers copied from port_sim viewer_panel.py; no physics."""
COLORS={'ART':'#39d9c3','internal':'#f4bd58','external':'#fb829d'}

MARKERS={'bay':'#566271','start':'#77e6ac','goal':'#bd9bff','art':COLORS['ART']}

def draw_symbol(canvas,kind,x,y,r=6,*,tags=()):
    """Use the exact same geometric symbols in the legend and on the map."""
    color=MARKERS[kind]
    if kind=='bay':
        canvas.create_oval(x-r,y-r,x+r,y+r,fill=color,outline='',tags=tags)
    elif kind=='start':
        canvas.create_polygon(x,y-r,x+r,y+r,x-r,y+r,fill=color,
                              outline='#0d3028',width=1,tags=tags)
    elif kind=='goal':
        canvas.create_polygon(x,y-r,x+r,y,x,y+r,x-r,y,fill='#211d38',
                              outline=color,width=2,tags=tags)
    else:
        canvas.create_oval(x-r,y-r,x+r,y+r,outline=color,width=2,tags=tags)
        canvas.create_line(x-r-3,y,x+r+3,y,fill=color,width=1,tags=tags)
        canvas.create_line(x,y-r-3,x,y+r+3,fill=color,width=1,tags=tags)
