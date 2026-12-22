"""Vehicle colors and map markers for the evaluation viewer."""

VEHICLE_STYLES = {
    ('ART', 'candidate'): ('ART', '#087d69'),
    ('internal', 'candidate'): ('自动驾驶内集卡', '#2454c6'),
    ('external', 'candidate'): ('自动驾驶外集卡', '#7536ac'),
    ('internal', 'human'): ('人驾内集卡', '#a65d00'),
    ('external', 'human'): ('人驾外集卡', '#c1323f'),
}

MARKERS = {
    'bay': '#566271',
    'start': '#219046',
    'goal': '#8a3caf',
    'art': VEHICLE_STYLES['ART', 'candidate'][1],
}

def draw_symbol(canvas,kind,x,y,r=6,*,tags=()):
    """Draw a map marker."""
    color=MARKERS[kind]
    if kind=='bay':
        canvas.create_oval(x-r,y-r,x+r,y+r,fill=color,outline='',tags=tags)
    elif kind=='start':
        canvas.create_polygon(x,y-r,x+r,y+r,x-r,y+r,fill=color,outline='',tags=tags)
    elif kind=='goal':
        canvas.create_polygon(x,y-r,x+r,y,x,y+r,x-r,y,fill='',
                              outline=color,width=2,tags=tags)
    else:
        canvas.create_oval(x-r,y-r,x+r,y+r,outline=color,width=2,tags=tags)
        canvas.create_line(x-r-3,y,x+r+3,y,fill=color,width=1,tags=tags)
        canvas.create_line(x,y-r-3,x,y+r+3,fill=color,width=1,tags=tags)
