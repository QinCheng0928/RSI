from __future__ import annotations

from typing import Any, Dict, List

from evolution.config import Rubric, ScenarioSpace, TaskSpec
from evolution.errors import ContractError
from evolution.framework import ProblemSpec
from evolution.llm import LLM
from evolution.models import Scenario, ScenarioProposal, ScenarioSuite
from evolution.storage import Store


class Tester:
    """Black-box prompt builder: takes no individual, source, operator or lineage."""
    __test__ = False

    def __init__(self, task: TaskSpec, space: ScenarioSpace, rubric: Rubric,
                 profile: str, spec: ProblemSpec, llm: LLM, store: Store):
        self.task, self.space, self.rubric = task, space, rubric
        self.profile, self.spec, self.llm, self.store = profile, spec, llm, store

    @staticmethod
    def ordered_unique(scenarios: List[Scenario]) -> List[Scenario]:
        """Keep first inclusion order; duplicates never refresh a scenario's age."""
        unique, names = {}, {}
        for scenario in scenarios:
            if scenario.scenario_id in names and names[scenario.scenario_id] != scenario.content_hash:
                raise ContractError("scenario ID cannot be reused with different inputs/seed")
            names[scenario.scenario_id] = scenario.content_hash
            unique.setdefault(scenario.content_hash, scenario)
        return list(unique.values())

    def build(self, generation: int, core: List[Scenario], previous: List[Scenario],
              regression: List[Scenario], coverage: Dict[str, Any],
              sanitized_feedback: List[Dict[str, Any]], prefix: str) -> ScenarioSuite:
        # Previous suite is the authoritative oldest-to-newest queue. Core seeds
        # the first suite only; regression labels do not reinsert evicted cases.
        history = self.ordered_unique(previous if previous or generation > 0 else core)
        limit = self.space.max_scenarios
        known = history[-limit:]
        known_ids = {scenario.scenario_id for scenario in known}
        # Caller supplies only scenario-level coverage and domain-sanitized symptoms.
        feedback = [{"scenario_id": item["scenario_id"], "symptom": item["symptom"]}
                    for item in sanitized_feedback if item["scenario_id"] in known_ids]
        payload = {"task": self.task.model_dump(), "scenario_space": self.space.model_dump(),
            "domain_context": self.spec.scenario_generation_context(self.space),
            "suite_policy": {"max_scenarios": limit, "eviction": "oldest_first",
                "order": "first inclusion, oldest to newest; new proposal list order breaks same-generation ties",
                "duplicate_refreshes_age": False, "core_and_regression_are_pinned": False,
                "instruction": "Propose at most max_scenarios scenarios. New unique scenarios append to the queue; overflow removes the oldest entries, including initial and regression cases."},
            "generation": generation, "coverage": coverage, "sanitized_feedback": feedback,
            "known_scenarios": [s.model_dump() for s in known]}
        def validate(proposal):
            names = {s.scenario_id: s.content_hash for s in history}
            for scenario in proposal.scenarios:
                try:
                    self.spec.validate_scenario(scenario)
                except ValueError as error:
                    raise ContractError(f"invalid generated scenario {scenario.scenario_id}: {error}") from error
                if scenario.scenario_id in names and names[scenario.scenario_id] != scenario.content_hash:
                    raise ContractError(f"scenario ID {scenario.scenario_id!r} cannot be reused with different "
                                        "inputs/seed; choose a new ID or preserve the known inputs/seed")
                names[scenario.scenario_id] = scenario.content_hash
        proposal = self.llm.ask(self.profile,
            "Design black-box test scenarios within the task's scenario space. "
            "Include boundary/coverage, regression, issue-driven and exploration cases. "
            "Use the domain_context schemas, physical dimensions, geometry and worked examples "
            "to check legality before returning scenarios. Respect strict inequalities; "
            "fractions are not distances. Suggested placements are optional and do not replace "
            "pairwise legality checks or start-to-goal reachability. Do not add domain_context "
            "fields to scenario inputs. "
            "Follow suite_policy: the active suite has at most five scenarios, evicting "
            "oldest entries first. Core and regression cases have no retention exemption. "
            "No algorithm implementation or lineage is available. Use stable scenario IDs.",
            payload, ScenarioProposal, prefix + "/testing/scenario_generation", validate=validate)
        self.store.save(prefix + "/testing/delta_suite.json", proposal)
        combined = self.ordered_unique(history + proposal.scenarios)
        retained = combined[-limit:]
        for scenario in retained:
            self.spec.validate_scenario(scenario)
        suite = ScenarioSuite(generation=generation, scenarios=retained,
            scenario_space_version=self.space.version, rubric_version=self.rubric.rubric_version)
        retained_ids = {s.scenario_id for s in retained}
        self.store.save(prefix + "/testing/suite.json", suite)
        self.store.save(prefix + "/testing/regression_suite.json",
            [s.model_dump() for s in regression if s.scenario_id in retained_ids])
        self.store.save(prefix + "/testing/scenario_selection.json", {
            "max_scenarios": limit, "policy": "oldest_first", "order": "oldest_to_newest",
            "retained_ids": [s.scenario_id for s in retained],
            "evicted_ids": [s.scenario_id for s in combined[:-limit]]})
        return suite
