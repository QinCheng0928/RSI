"""Direct controls for the original port's equivalent bicycle vehicle model.

SI units. The pose origin, wheelbase and four-wheel-steering convention match
native.models.VehicleSpec. No route, tracker, traffic controller or safety veto
is consulted here. Speed is forward-only; actuator saturation is recorded.
"""
import math

from .native.geometry import wrap


def steering_limit(spec):
    return min(spec.max_steer, math.atan(spec.effective_wheelbase / spec.min_radius))


def advance(state, control, spec, dt, max_step=0.01):
    acceleration = max(-spec.braking, min(spec.acceleration, control['acceleration']))
    rate = max(-spec.steering_rate, min(spec.steering_rate, control['steering_rate']))
    saturated = (acceleration != control['acceleration'] or rate != control['steering_rate'])
    out = dict(state)
    elapsed, distance = 0.0, 0.0
    samples = []
    max_lateral = 0.0
    bound = steering_limit(spec)
    while elapsed < dt - 1e-12:
        v, delta = out['speed'], out['steering']
        a, r = acceleration, rate
        if (v <= 1e-12 and a < 0) or (v >= spec.max_speed - 1e-12 and a > 0):
            saturated = saturated or (v >= spec.max_speed - 1e-12 and acceleration > 0)
            a = 0.0
        if (delta <= -bound + 1e-12 and r < 0) or (delta >= bound - 1e-12 and r > 0):
            r = 0.0
            saturated = saturated or rate != 0.0
        h = min(max_step, dt - elapsed)
        if a:
            h = min(h, ((spec.max_speed if a > 0 else 0.0) - v) / a)
        if r:
            h = min(h, ((bound if r > 0 else -bound) - delta) / r)
        if h < 1e-12:
            raise ValueError('degenerate actuator integration interval')
        wheelbase = spec.effective_wheelbase

        def derivative(t, heading):
            velocity = v + a * t
            return (velocity * math.cos(heading), velocity * math.sin(heading),
                    velocity * math.tan(delta + r * t) / wheelbase)

        heading = out['heading']
        k1 = derivative(0.0, heading)
        k2 = derivative(h / 2, heading + h * k1[2] / 2)
        k3 = derivative(h / 2, heading + h * k2[2] / 2)
        k4 = derivative(h, heading + h * k3[2])
        for index, key in enumerate(('x', 'y', 'heading')):
            out[key] += h * (k1[index] + 2 * k2[index] + 2 * k3[index] + k4[index]) / 6
        out['heading'] = wrap(out['heading'])
        out['speed'] = max(0.0, min(spec.max_speed, v + a * h))
        out['steering'] = max(-bound, min(bound, delta + r * h))
        distance += (v + out['speed']) * h / 2
        elapsed += h
        for velocity, angle in ((v, delta), (out['speed'], out['steering'])):
            max_lateral = max(max_lateral, velocity ** 2 * abs(math.tan(angle)) / wheelbase)
        samples.append((elapsed / dt, dict(out)))
    return out, samples, {'distance_m': distance, 'saturated': saturated,
                          'max_lateral_acceleration': max_lateral,
                          'applied_acceleration': (out['speed'] - state['speed']) / dt,
                          'applied_steering_rate': (out['steering'] - state['steering']) / dt}
