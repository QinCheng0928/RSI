"""Compact public placement facts for the scenario designer, not candidate code."""
import copy
import hashlib
import math
from functools import lru_cache

from .environment.native.geometry import boxes_overlap, wrap
from .environment.world import (DURATION_RANGE_S, MAP_FILE, MAX_CONTROLLED, MAX_HUMANS,
    MAX_INITIAL_SPEED, MAX_SEED, MAX_TOTAL, PLACEMENT_MARGIN_M, ROUTE_DISTANCE_RANGE_M,
    SPECS, box, off_road, road_map)


def inputs_schema():
    endpoint = {'type':'object','additionalProperties':False,'required':['lane_id','fraction'],
        'properties':{'lane_id':{'type':'string'},'fraction':{'type':'number','minimum':0,'maximum':1}}}
    def vehicle(human):
        properties = {'id':{'type':'string','minLength':1,'maxLength':64},
            'kind':{'type':'string','enum':['internal','external'] if human else ['ART','internal','external']},
            'loaded':{'type':'boolean'},'start':endpoint,'goal':endpoint,
            'speed':{'type':'number','minimum':0,'maximum':MAX_INITIAL_SPEED}}
        if human:
            properties['behavior'] = {'enum':['cautious','normal','assertive']}
        return {'type':'object','additionalProperties':False,
                'required':['id','kind','loaded','start','goal'],'properties':properties}
    return {'type':'object','additionalProperties':False,
        'required':['duration_s','controlled_vehicles','human_vehicles'],
        'properties':{'duration_s':{'type':'number','minimum':DURATION_RANGE_S[0],'maximum':DURATION_RANGE_S[1]},
            'controlled_vehicles':{'type':'array','minItems':1,'maxItems':MAX_CONTROLLED,'items':vehicle(False)},
            'human_vehicles':{'type':'array','maxItems':MAX_HUMANS,'items':vehicle(True)}}}


def relevant_lanes(space):
    lanes = {item['lane_id'] for item in space.parameter_ranges.get('route_catalog',[])}
    for scenario in space.parameter_ranges.get('interaction_templates',[]):
        for name in ('controlled_vehicles','human_vehicles'):
            for row in scenario.get('inputs',{}).get(name,[]):
                lanes.update(row[key]['lane_id'] for key in ('start','goal'))
    return tuple(sorted(lanes))


@lru_cache(maxsize=8)
def geometry_context(lanes):
    road = road_map()
    catalog = []
    # Every emitted slot fits every supported body, and all emitted slots are
    # pairwise disjoint at the real validator's per-body placement margin.
    largest_length = max(spec.length for spec in SPECS.values())
    largest_width = max(spec.width for spec in SPECS.values())
    radius = math.hypot(largest_length/2+PLACEMENT_MARGIN_M,
                        largest_width/2+PLACEMENT_MARGIN_M)
    pitch = 2*radius+0.5
    slot_boxes, slots = [], []
    for lane in lanes:
        length = road.line_stations[lane][-1]
        headings = [road.lane_pose(lane,f)['heading'] for f in (0.1,0.3,0.5,0.7,0.9)]
        near_straight = max(abs(wrap(h-headings[0])) for h in headings)<0.01
        stations = [pitch/2+i*pitch for i in range(max(0,int(length/pitch)))]
        local_slots = []
        for station in stations:
            fraction = station/length
            pose = road.lane_pose(lane,fraction)
            if any(off_road(pose,spec) is not None for spec in SPECS.values()):
                continue
            candidate = (pose['x'],pose['y'],pose['heading'],largest_length,largest_width)
            if any(boxes_overlap(candidate,previous,margin=PLACEMENT_MARGIN_M) for previous in slot_boxes):
                continue
            slot_id = 'slot_%03d' % len(slots)
            slots.append(dict(slot_id=slot_id,lane_id=lane,fraction=fraction,**pose))
            slot_boxes.append(candidate)
            local_slots.append(slot_id)
        catalog.append({'lane_id':lane,'length_m':length,'near_straight_hint':near_straight,
                        'sampled_poses':[dict(fraction=f,**road.lane_pose(lane,f)) for f in (0.15,0.3,0.5,0.7,0.88)],
                        'successors':road.successors[lane],'suggested_slot_ids':local_slots})
    return {'map_sha256':hashlib.sha256(MAP_FILE.read_bytes()).hexdigest(),
            'lane_catalog':catalog,'suggested_placement_layout':slots,
            'placement_layout_notes':[
                'Each distinct slot in this layout fits all supported vehicle bodies and is disjoint from every other slot at the placement margin.',
                'Choose distinct slots within the complete start set and separately within the complete goal set, including humans.',
                'A slot may be reused across the start and goal sets; no vehicle may have the same start and goal.',
                'Slots are optional suggestions, not a whitelist. Output lane_id/fraction only, not slot IDs or x/y.',
                'Slot geometry is checked, but arbitrary start/goal slot pairs still require directed reachability, route-distance and dynamic-feasibility checks.',
                'Endpoints between suggested slots are not automatically legal. Fractions in route_catalog are recommendations; enforce the actual schema and validator.',
            ]}


def build_context(space):
    dimensions = {}
    for (kind,loaded),spec in sorted(SPECS.items()):
        dimensions.setdefault(kind,{})['loaded' if loaded else 'empty'] = {
            'length_m':spec.length,'width_m':spec.width,'max_speed_mps':spec.max_speed,
            'max_initial_speed_mps':min(MAX_INITIAL_SPEED,spec.max_speed)}
    required_gaps = []
    kinds = sorted({kind for kind,_ in SPECS})
    for index,a in enumerate(kinds):
        for b in kinds[index:]:
            gap = max((SPECS[a,la].length+SPECS[b,lb].length)/2+2*PLACEMENT_MARGIN_M
                      for la in (False,True) for lb in (False,True))
            required_gaps.append({'kinds':[a,b],'minimum_center_gap_m_exclusive':gap})
    geometry = copy.deepcopy(geometry_context(relevant_lanes(space)))
    examples = []
    for lane in geometry['lane_catalog']:
        if lane['near_straight_hint']:
            required = (SPECS['ART',False].length+SPECS['internal',False].length)/2+2*PLACEMENT_MARGIN_M
            examples.append({'lane_id':lane['lane_id'],'length_m':lane['length_m'],
                'kinds':['ART','internal'],'goal_fractions':[0.75,0.88],
                'station_gap_m':0.13*lane['length_m'],
                'required_center_gap_m_exclusive':required,
                'violates_straight_longitudinal_gap_rule':0.13*lane['length_m']<=required,
                'instruction':'Compute station gap first; do not assume a fraction difference of 0.13 is safe. Full body checks still decide validity.'})
            break
    return {'scenario_inputs_schema':inputs_schema(),'vehicle_specs':dimensions,
        'limits':{'controlled_max':MAX_CONTROLLED,'human_max':MAX_HUMANS,'total_max':MAX_TOTAL,
                  'route_distance_m':list(ROUTE_DISTANCE_RANGE_M),'seed_integer_range':[0,MAX_SEED]},
        'placement_rules':{'margin_per_body_m':PLACEMENT_MARGIN_M,
            'applies_to':'All vehicle pairs, candidate-candidate, candidate-human and human-human. Check starts and goals separately.',
            'same_straight_lane_formula':'abs(f_i-f_j)*lane_length_m > (length_i+length_j)/2 + 2*margin_per_body_m',
            'same_parallel_heading_lateral_formula':'abs(lateral_center_gap_m) > (width_i+width_j)/2 + 2*margin_per_body_m also separates aligned bodies.',
            'general_geometry':'Validator uses oriented-rectangle SAT with the margin added on every body side; equality/contact is invalid. Station distance alone is insufficient on curved roads or across lanes.',
            'conservative_any_heading_formula':'Euclidean center distance > hypot(length_i/2+margin,width_i/2+margin) + hypot(length_j/2+margin,width_j/2+margin) is sufficient for disjoint bodies.',
            'aligned_pair_minimum_center_gaps':required_gaps},
        'worked_spacing_examples':examples,
        'preflight_checklist':[
            'Use only declared schema keys and real lane IDs; check finite numeric types, IDs and counts including total<=16.',
            'Match kind/loaded speed limits, and human-only behavior. Human ART is not supported.',
            'Check road-contained full footprints, not centers, at every start and goal.',
            'Check every start pair and every goal pair, including all human endpoints; touching placement margins is invalid.',
            'Convert fractions to metres using the supplied lane length before evaluating parking capacity.',
            'Verify a directed route of the allowed length. Earlier goals on the same lane require a directed cycle.',
            'Account for parked arrivals as physical obstacles, scene horizon, braking and turning feasibility.',
            'Do not force maximum fleet size onto too few lanes or parking slots; use different lanes or smaller fleets when capacity is inadequate.',
        ],**geometry}
