"""Bounded views of complete execution records for model requests."""

from evolution.errors import ContractError, InfrastructureError
from evolution.llm import build_request
from evolution.models import AnalystOutput, TraceSummary, canonical

SNIPPET_RADIUS = 10  # Simulation steps on each side of a cited observation.


def evidence_refs(value):
    if isinstance(value, dict):
        refs = set(value.get("evidence_refs", []))
        if "evidence_id" in value:
            refs.add(value["evidence_id"])
        for item in value.values():
            refs.update(evidence_refs(item))
        return refs
    if isinstance(value, list):
        return set().union(*(evidence_refs(item) for item in value)) if value else set()
    return set()


class TraceContext:
    def __init__(self, cfg, llm, store):
        self.cfg, self.llm, self.store = cfg, llm, store

    def fits(self, profile, role, payload, schema):
        settings = self.cfg.models[profile]
        return len(canonical(build_request(settings, role, payload, schema)).encode("utf-8")) <= settings.max_input_bytes

    def ask(self, profile, role, payload, schema, prefix, validate=None):
        if not self.fits(profile, role, payload, schema):
            size = len(canonical(build_request(self.cfg.models[profile], role, payload, schema)).encode("utf-8"))
            raise InfrastructureError(f"model input budget exceeded: {size} > "
                                      f"{self.cfg.models[profile].max_input_bytes} bytes at {prefix}")
        if validate is None:
            return self.llm.ask(profile, role, payload, schema, prefix)
        return self.llm.ask(profile, role, payload, schema, prefix, validate=validate)

    def groups(self, items, build, profile, role, schema):
        groups, current = [], []
        for item in items:
            if not self.fits(profile, role, build(current + [item]), schema):
                if not current:
                    raise InfrastructureError("one input item exceeds the model input budget; "
                                              "increase max_input_bytes or reduce fixed request context")
                groups.append(current)
                current = []
                if not self.fits(profile, role, build(current + [item]), schema):
                    raise InfrastructureError("one input item exceeds the model input budget")
            current.append(item)
        if current or not groups:
            groups.append(current)
        return groups

    def summarize(self, profile, items, common, prefix):
        role = ("Summarize all supplied observations concisely, retaining normal behavior, strengths, "
                "possible problems, alternative explanations and limitations. Preserve scenario and episode "
                "identities, condition/intensity differences, terminal outcomes and material opposing evidence. "
                "A shorter time to a different terminal outcome does not by itself imply better task performance. "
                "Keep confirmed findings distinct from hypotheses. Do not invent metrics or observations. "
                "Cite only supplied evidence IDs. Later summaries must preserve material differences across "
                "all supplied parts, not count opinions or select only one part. Output at most 1000 characters.")
        build = lambda parts: {**common, "parts": parts}
        for level in range(12):
            groups = self.groups(items, build, profile, role, TraceSummary)
            notes = []
            for index, group in enumerate(groups):
                available = evidence_refs(group)
                def validate(note):
                    invalid = set(note.evidence_refs) - available
                    if invalid or available and not note.evidence_refs:
                        raise ContractError("summary must cite available evidence: "
                            f"invalid_refs={sorted(invalid)}, at_least_one_required={bool(available)}; "
                            "copy evidence IDs exactly from the supplied parts")
                note = self.ask(profile, role, build(group), TraceSummary,
                                f"{prefix}/level_{level:02d}/part_{index:04d}", validate=validate)
                self.store.save(f"{prefix}/level_{level:02d}/part_{index:04d}.json", note)
                notes.append(note.model_dump())
            if len(notes) == 1:
                return notes[0]
            if level and len(notes) >= len(items):
                raise InfrastructureError("summaries cannot fit together within max_input_bytes")
            items = notes
        raise InfrastructureError("summary reduction exceeded its depth limit")

    def analyze(self, ref, profile, common, role, prefix, schema=AnalystOutput):
        record = self.store.load_execution(ref)
        aliases = {f"E{index}": e.evidence_id for index, e in enumerate(record.evidence)}
        common = {**common, "scenario_id": record.scenario_id, "seed": record.execution_key.seed,
                  "execution_status": record.result.status.value, "failure_category": record.result.failure_category,
                  "result_context": record.result.context}
        payload = {**common, "observations": [{"evidence_id": alias,
            "observation": {k: v for k, v in e.observation.items() if k != "context"}}
            for alias, e in zip(aliases, record.evidence)],
            "stdout": record.result.stdout, "stderr": record.result.stderr}
        def validate(result, allowed=None):
            allowed = set(aliases) if allowed is None else allowed
            refs = set(result.evidence_refs)
            if isinstance(result, AnalystOutput):
                if len({c.claim_id for c in result.claims}) != len(result.claims):
                    raise ContractError("duplicate analyst claim ID within a scenario; assign unique claim_id values")
                for claim in result.claims:
                    if claim.scenario_id != record.scenario_id or not claim.hypothesis_only:
                        raise ContractError(f"claim {claim.claim_id} must have scenario_id={record.scenario_id!r} "
                                            "and hypothesis_only=true")
                    refs.update(claim.evidence_refs)
            invalid = refs - allowed
            if invalid or allowed and not result.evidence_refs:
                raise ContractError("analysis must cite supplied evidence without inventing references: "
                    f"invalid_refs={sorted(invalid)}, allowed_ids={sorted(allowed)}, "
                    f"nonempty_summary_evidence_refs_required={bool(allowed)}; "
                    "correct both structured citations and citations in the summary and claims")
        if self.fits(profile, role, payload, schema):
            result = self.ask(profile, role, payload, schema, prefix + "/joint_analysis", validate=validate)
        else:
            result = self._analyze_windows(payload, profile, role, schema, prefix, validate, ref)
        self.store.save(prefix + "/evidence_aliases.json", {"record_ref": ref, "aliases": aliases})
        updates = {"evidence_refs": [aliases[ref] for ref in result.evidence_refs]}
        if isinstance(result, AnalystOutput):
            updates["claims"] = [claim.model_copy(update={"evidence_refs": [aliases[ref] for ref in claim.evidence_refs]})
                                 for claim in result.claims]
        return result.model_copy(update=updates)

    @staticmethod
    def _time_bundles(observations):
        """Group all cars' decisions and states by episode/step, never by car.

        Evidence ordinals are not control steps. Missing step metadata remains
        an intact singleton; it must not be discarded or assigned a fake time.
        """
        episodes = {}
        for index, item in enumerate(observations):
            data = item["observation"].get("data", {})
            step = data.get("step") if isinstance(data, dict) else None
            episode = data.get("episode") if isinstance(data, dict) else None
            key = canonical(episode) if type(step) in (int, float) else "unstepped_%d" % index
            episodes.setdefault(key, {}).setdefault(step, []).append(item)
        return [list(sorted(steps.items(), key=lambda pair: pair[0])) for steps in episodes.values()]

    def _analyze_windows(self, payload, profile, role, schema, prefix, validate, record_ref):
        """Send every raw sample, then review bounded reports against raw evidence.

        The existing AnalystOutput/TraceSummary contracts and callers stay the
        same. Full records remain on disk; no sampling or rounding is performed.
        """
        observations = payload["observations"]
        lookup = {item["evidence_id"]: item for item in observations}
        fixed = {key: value for key, value in payload.items() if key != "observations"}
        part_role = role + (
            " This request is one chronological window, not the whole scenario. Analyze every supplied "
            "raw sample and all vehicles together. Decisions at step s cause state s+1; keep episodes "
            "separate. Report normal behavior, suspected problems, opposing evidence, and unfinished "
            "interactions needing cross-window review. Cite only observations supplied in this request. "
            "Keep the report concise, but retain material issues and uncertainty.")
        budget = self.cfg.models[profile].max_input_bytes
        if not self.fits(profile, part_role, {**fixed, "observations": []}, schema):
            raise InfrastructureError("fixed analysis context/logs exceed max_input_bytes even without "
                                      "trajectory samples; they must be split separately")

        def flatten(bundles):
            unique = {}
            for _, items in bundles:
                for item in items:
                    unique.setdefault(item["evidence_id"], item)
            return list(unique.values())

        windows, neighbors = [], {}
        for bundles in self._time_bundles(observations):
            # Closing state makes the last action's actual result visible.
            def build(start, end):
                items = flatten(bundles[start:end])
                if end < len(bundles) and bundles[end - 1][0] is not None:
                    if bundles[end][0] == bundles[end - 1][0] + 1:
                        items += [item for item in bundles[end][1]
                                  if item["observation"].get("kind") == "trajectory"]
                data = items[0]["observation"].get("data", {})
                episode = data.get("episode") if isinstance(data, dict) else None
                return {**fixed, "observations": items, "window": {"episode": episode,
                    "first_step": bundles[start][0], "last_step": bundles[end - 1][0],
                    "scope": "partial episode; closing state may be from the next step"}}

            for index, (_, items) in enumerate(bundles):
                local = flatten(bundles[max(0, index - 1):index + 2])
                for item in items:
                    neighbors[item["evidence_id"]] = local
            start = 0
            while start < len(bundles):
                lo, hi, end = start + 1, len(bundles), start
                # Full serialized request size includes schemas and JSON escaping.
                # Reserve 20% for validation correction and report overhead.
                while lo <= hi:
                    mid = (lo + hi) // 2
                    size = len(canonical(build_request(self.cfg.models[profile], part_role,
                                                       build(start, mid), schema)).encode("utf-8"))
                    if size <= int(budget * .8):
                        end, lo = mid, mid + 1
                    else:
                        hi = mid - 1
                if end == start:
                    end = start + 1
                    if not self.fits(profile, part_role, build(start, end), schema):
                        raise InfrastructureError("one complete analysis time step plus its closing state "
                                                  "exceeds max_input_bytes; cannot split vehicles silently")
                windows.append(build(start, end))
                if end == len(bundles):
                    break
                # Up to ten steps of overlap, bounded to a quarter-window so
                # even tiny budgets always make forward progress.
                start = end - min(10, (end - start) // 4)

        planned = {item["evidence_id"] for window in windows for item in window["observations"]}
        if planned != set(lookup):
            raise ContractError("analysis window plan does not cover every raw evidence item")
        parts, coverage, covered, claims = [], [], set(), []
        for index, window in enumerate(windows):
            supplied = {item["evidence_id"] for item in window["observations"]}
            location = f"{prefix}/windows/part_{index:04d}"
            result = self.ask(profile, part_role, window, schema, location,
                              validate=lambda value, allowed=supplied: validate(value, allowed))
            self.store.save(location + "/analysis.json", result)
            parts.append({"window": window["window"], "analysis": result.model_dump()})
            if isinstance(result, AnalystOutput):
                claims.extend(claim.model_copy(update={"claim_id": f"part_{index}:{claim.claim_id}"})
                              for claim in result.claims)
            covered.update(supplied)
            coverage.append({"part": index, **window["window"], "evidence_aliases": sorted(supplied),
                "request_bytes": len(canonical(build_request(self.cfg.models[profile], part_role,
                                                              window, schema)).encode("utf-8"))})
        if covered != set(lookup):
            raise ContractError("not every raw evidence item received a completed analysis")
        self.store.save(prefix + "/window_coverage.json", {"record_ref": record_ref,
            "total_evidence": len(lookup), "covered_evidence": len(covered), "complete": True,
            "windows": coverage, "limitations": "All samples were supplied; model comprehension is not guaranteed."})

        review_role = role + (
            " Review ALL chronological window reports together, including different episodes/intensities. "
            "Each report is a partial interpretation. Use supplied original evidence and neighboring steps "
            "to recheck cross-window waiting, deadlock, instability, and unfinished interactions. "
            "Overlapping reports are not independent evidence. Preserve opposing explanations and limitations. "
            "Do not claim to have inspected unsupplied raw intervals. Keep the synthesis concise. "
            "Citations must refer to supplied raw observations or evidence cited in the supplied reports.")

        def review_payload(group, adjacent=True):
            cited = evidence_refs(group)
            raw = {}
            for alias in sorted(cited):
                items = neighbors[alias] if adjacent else [lookup[alias]]
                for item in items:
                    raw.setdefault(item["evidence_id"], item)
            return {**fixed, "parts": group, "observations": list(raw.values()),
                    "review_scope": "window reports plus cited raw evidence; complete raw coverage is in window_coverage.json"}

        # Hierarchical synthesis keeps the final cross-window request bounded.
        # Every leaf report is processed; a single oversized report fails loudly.
        for level in range(12):
            def build(group):
                result = review_payload(group)
                if not self.fits(profile, review_role, result, schema):
                    result = review_payload(group, adjacent=False)
                if level and not self.fits(profile, review_role, result, schema):
                    # Raw rechecks were performed at the preceding review
                    # level. Higher-level synthesis may use those reports;
                    # otherwise distant citations would prevent any reduction.
                    result = {**fixed, "parts": group, "observations": [],
                        "review_scope": "hierarchical synthesis of previously raw-reviewed reports; "
                                        "no new raw observations in this request"}
                return result
            groups = self.groups(parts, build, profile, review_role, schema)
            notes = []
            for index, group in enumerate(groups):
                request = build(group)
                allowed = evidence_refs(request) & set(lookup)
                location = f"{prefix}/window_review/level_{level:02d}/part_{index:04d}"
                result = self.ask(profile, review_role, request, schema, location,
                                  validate=lambda value, allowed=allowed: validate(value, allowed))
                self.store.save(location + "/analysis.json", result)
                ranges = [window for part in group for window in
                          ([part["window"]] if "window" in part else part.get("windows", []))]
                notes.append({"windows": ranges, "analysis": result.model_dump()})
                if isinstance(result, AnalystOutput):
                    claims.extend(claim.model_copy(update={"claim_id": f"review_{level}_{index}:{claim.claim_id}"})
                                  for claim in result.claims)
            if len(notes) == 1:
                # Keep all reported hypotheses, even if a later summary omits
                # one. Existing downstream arbitration handles their validity.
                if isinstance(result, AnalystOutput):
                    result = result.model_copy(update={"claims": claims})
                return result
            if level and len(notes) >= len(parts):
                raise InfrastructureError("window analysis reports cannot be reduced within max_input_bytes")
            parts = notes
        raise InfrastructureError("window analysis reduction exceeded its depth limit")

    @staticmethod
    def snippets(uses, refs, radius=SNIPPET_RADIUS):
        refs, output = set(refs), []
        for used in uses:
            evidence = used.record.evidence
            positions = set()
            for index, item in enumerate(evidence):
                if item.evidence_id not in refs:
                    continue
                data = item.observation.get("data", {})
                episode = data.get("episode") if isinstance(data, dict) else None
                step = data.get("step") if isinstance(data, dict) else None
                for neighbor in range(max(0, index - radius), min(len(evidence), index + radius + 1)):
                    other = evidence[neighbor].observation
                    other_data = other.get("data", {})
                    other_episode = other_data.get("episode") if isinstance(other_data, dict) else None
                    if other.get("kind") == item.observation.get("kind") and other_episode == episode:
                        positions.add(neighbor)
                if radius and isinstance(step, (int, float)):
                    for neighbor, other_item in enumerate(evidence):
                        other_data = other_item.observation.get("data", {})
                        if (isinstance(other_data, dict) and other_data.get("episode") == episode
                                and isinstance(other_data.get("step"), (int, float))
                                and abs(other_data["step"] - step) <= radius):
                            positions.add(neighbor)
            output.extend({"scenario_id": used.record.scenario_id, "evidence_id": evidence[index].evidence_id,
                "observation": {k: v for k, v in evidence[index].observation.items() if k != "context"}}
                for index in sorted(positions))
        return output

    def with_evidence(self, payload, uses, refs, profile, role, schema):
        for radius in (SNIPPET_RADIUS, 1, 0):
            result = {**payload, "evidence": self.snippets(uses, refs, radius)}
            if self.fits(profile, role, result, schema):
                return result
        return result
