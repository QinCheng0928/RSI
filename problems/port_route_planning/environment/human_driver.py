"""Seeded human traffic, with private profiles and reactive driving.

Humans follow fixed start/goal routes, respond to nearby vehicles and negotiate
crossings. They are not controlled by the candidate. This is a deliberately
bounded fixed driver model, not a full migration of the old sampling planner.
"""
import random

from .controller import follow


class HumanDriver:
    def __init__(self, rows, seed):
        rng = random.Random(seed)
        self.routes = {row['id']: row['reference'] for row in rows if row['role'] == 'human'}
        self.profiles = {}
        for row in sorted(rows, key=lambda r: r['id']):
            if row['role'] != 'human':
                continue
            speed, headway = {'cautious': (2.0, 3.0), 'normal': (3.0, 2.0),
                              'assertive': (4.0, 1.2)}[row['behavior']]
            self.profiles[row['id']] = speed * rng.uniform(0.9, 1.1), headway

    def actions(self, vehicles, dt):
        output = {}
        for vehicle in vehicles:
            key = vehicle['id']
            if key in self.routes and not vehicle['arrived']:
                speed, headway = self.profiles[key]
                output[key] = follow(vehicle, self.routes[key], vehicles, dt, speed, headway)
        return output
