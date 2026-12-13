from __future__ import annotations

import fcntl
from contextlib import contextmanager
from pathlib import Path
from typing import Optional

from evolution.config import ProblemConfig, config_fingerprint, load_symbol
from evolution.errors import ContractError, EvolutionError
from evolution.evaluation import Evaluator, Selector
from evolution.framework import ProblemSpec, Simulator
from evolution.generation import Developer
from evolution.llm import LLM, OpenAIClient
from evolution.models import Individual, Population, Scenario, ScenarioSuite, Status
from evolution.storage import Store, atomic_text, is_within
from evolution.testing import Executor, Tester


@contextmanager
def run_lock(store: Store):
    with store.path("run.lock").open("a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ContractError("another process is already writing this run") from error
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


class Evolution:
    def __init__(self, cfg: ProblemConfig, problem_directory: Path, store: Store,
                 llm: Optional[LLM] = None, simulator: Optional[Simulator] = None,
                 spec: Optional[ProblemSpec] = None):
        self.cfg, self.directory, self.store = cfg, problem_directory.resolve(), store
        if is_within(store.root, self.directory):
            raise ContractError("run storage must be outside the problem directory")
        self.fingerprint = config_fingerprint(cfg, self.directory)
        self.spec = spec if spec is not None else load_symbol(cfg.spec)
        if not isinstance(self.spec, ProblemSpec):
            raise ContractError("problem spec must implement ProblemSpec")
        self.llm = llm if llm is not None else OpenAIClient(cfg.models, store)
        self.simulator = simulator if simulator is not None else load_symbol(cfg.execution.simulator)()
        self.executor = Executor(cfg.execution, self.simulator, store, self.fingerprint)
        self.developer = Developer(cfg, self.directory, self.llm, store)
        self.tester = Tester(cfg.task, cfg.scenario_space, cfg.rubric, cfg.agents.tester, self.spec, self.llm, store)
        self.evaluator = Evaluator(cfg, self.spec, self.llm, store)
        self.selector = Selector(cfg.genetics, cfg.experiment.population_size, cfg.experiment.seed)

    def prepare(self) -> None:
        frozen = {"config_hash": self.fingerprint, "config": self.cfg.model_dump(mode="json")}
        if self.store.path("config/resolved.json").exists():
            if self.store.read("config/resolved.json") != frozen:
                raise ContractError("run configuration/problem files changed; use a new run ID")
        else:
            self.store.save("config/resolved.json", frozen)
            manifest = {}
            for path in sorted(self.directory.rglob("*")):
                if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc":
                    ref = self.store.object({"bytes_hex": path.read_bytes().hex()})
                    manifest[str(path.relative_to(self.directory))] = ref
            self.store.save("config/problem_files.json", manifest)
            framework = Path(__file__).parent
            core_manifest = {str(path.relative_to(framework)): self.store.object({"bytes_hex": path.read_bytes().hex()})
                             for path in sorted(framework.rglob("*.py"))}
            self.store.save("config/framework_files.json", core_manifest)
        if not self.store.path("experiment_manifest.json").exists():
            self.manifest("PREPARED", None)

    def manifest(self, status: str, population: Optional[Population], reason: Optional[str] = None) -> dict:
        assessments = population.assessments if population else []
        deployable = [a.individual.individual_id for a in assessments
                      if a.status == Status.EXECUTABLE and a.correctness_pass and a.comparable]
        result = {"P": self.cfg.experiment.population_size, "N": self.cfg.experiment.generations,
            "m": self.cfg.evaluation.anomaly_analyst_count,
            "bootstrap_completed": population is not None,
            "generations_completed": population.generation if population else 0,
            "final_population": population.population_ids if population else [],
            "individual_states": [{"individual_id": a.individual.individual_id, "status": a.status.value,
                "correctness_pass": a.correctness_pass,
                "needs_repair": a.needs_repair,
                "comparable": a.comparable} for a in assessments],
            "executable_count": len(deployable),
            "invalid_count": sum(a.status != Status.EXECUTABLE for a in assessments),
            "deployable_ids": deployable, "deployment_message": "See deployable_ids for executable candidates that passed evaluation" if deployable else "No deployable algorithms",
            "status": status, "reason": reason, "config_hash": self.fingerprint}
        if status == "COMPLETED" and population is not None:
            result["recommendation_ref"] = self.export_recommendation(population)
        self.store.pointer("experiment_manifest.json", result)
        return result

    def export_recommendation(self, population: Population) -> str:
        """Export an evaluated decision without inventing a total quality order."""
        report = self.store.read(population.selection_report_ref)
        eligible = set(report["executable_pool_ids"])
        defeats = {key: set() for key in eligible}
        wins = {key: set() for key in eligible}
        for pair in report["comparison_graph"]:
            a, b = pair["individual_a"], pair["individual_b"]
            if a not in eligible or b not in eligible or not pair["order_consistent"]:
                continue
            if pair["winner"] == "B_BETTER":
                a, b = b, a
            elif pair["winner"] != "A_BETTER":
                continue
            defeats[b].add(a)
            wins[a].add(b)
        frontier = sorted(key for key in eligible if not defeats[key])
        # A cycle prevents an undefeated frontier. Keep uncertainty explicit,
        # and export a selected executable representative for practical use.
        choices = frontier or sorted(eligible)
        preferred = next((key for key in population.population_ids if key in choices),
                         choices[0] if choices else None)
        unique = preferred is not None and len(eligible) > 1 and wins[preferred] == eligible - {preferred}
        recommendation = {"generation": population.generation,
            "status": ("NO_VALID_CANDIDATE" if preferred is None else
                       "ONLY_VALID_CANDIDATE" if len(eligible) == 1 else
                       "UNIQUE_PREFERENCE_WINNER" if unique else
                       "UNRESOLVED_FRONTIER" if frontier else "CYCLIC_PREFERENCES"),
            "recommended_id": preferred, "undefeated_ids": frontier,
            "unique_best_supported": unique, "selection_report_ref": population.selection_report_ref,
            "scope": "Final common scenario suite and evidence-backed pairwise judgments; no numerical fitness or global optimality claim."}
        if preferred is not None:
            individual = Individual.model_validate(self.store.read(f"individuals/{preferred}/metadata.json"))
            source = self.store.source(individual)
            target = self.store.path("final/algorithm.py")
            if target.exists() and target.read_text() != source["algorithm.py"]:
                raise ContractError("final recommendation source changed")
            atomic_text(target, source["algorithm.py"])
            recommendation.update(algorithm_ref="final/algorithm.py", code_hash=individual.code_hash,
                                  source_ref=individual.artifact_ref)
        return self.store.save("final/best.json", recommendation)

    def previous_state(self, population: Optional[Population]) -> dict:
        if population is None:
            return {"suite": [], "core": [], "feedback": [], "coverage": {}}
        report = self.store.read(population.selection_report_ref)
        return self.store.read(report["runtime_state_ref"])

    def load_offspring(self, generation: int, parents: list, prefix: str) -> list:
        manifest = self.store.read(prefix + "/generation/offspring_manifest.json")
        ids = manifest["produced_ids"]
        if (manifest["generation"] != generation or manifest["target_count"] != self.cfg.experiment.population_size
                or len(ids) != self.cfg.experiment.population_size or len(set(ids)) != len(ids)):
            raise ContractError("saved offspring manifest is incomplete or inconsistent")
        offspring = [Individual.model_validate(self.store.read(f"individuals/{key}/metadata.json")) for key in ids]
        parent_ids = {a.individual.individual_id for a in parents}
        for key, individual in zip(ids, offspring):
            if (individual.individual_id != key or individual.generation_born != generation
                    or not set(individual.parent_ids) <= parent_ids
                    or not self.store.read(individual.lineage_ref)["output_ref"].startswith(prefix + "/generation/")):
                raise ContractError("saved offspring identity/generation mismatch")
            self.store.source(individual)
        return offspring

    def run(self) -> dict:
        with run_lock(self.store):
            self.prepare()
            population = self.store.load_population(self.cfg.experiment.population_size)
            if population and population.config_hash != self.fingerprint:
                raise ContractError("population configuration differs from frozen run")
            reviewed_memory = []
            for path in sorted(self.store.path("populations").glob("gen_*.json"))[-3:]:
                committed = self.store.read(str(path.relative_to(self.store.root)))
                report_ref = committed["selection_report_ref"]
                attempt = report_ref.rsplit("/evaluation/", 1)[0]
                reviewed_memory.append(self.store.read(attempt + "/memory_event.json"))
            if population and population.generation == self.cfg.experiment.generations:
                self.store.discard_uncommitted(population.generation)
                return self.manifest("COMPLETED", population)
            try:
                ready = False
                start = population.generation + 1 if population else 0
                for generation in range(start, self.cfg.experiment.generations + 1):
                    prefix, stage = self.store.resume_generation(generation)
                    if stage != "EVALUATION" and not ready:
                        self.executor.check_readiness()
                        ready = True
                    previous = self.previous_state(population)
                    parents = population.assessments if population else []
                    if stage == "GENERATION":
                        developer_feedback = {"selected_assessments": [a.model_dump(mode="json") for a in parents],
                            "reviewed_memory": reviewed_memory, "behavior_feedback": {}}
                        for parent in parents:
                            if parent.profile_ref:
                                profile = self.store.read(parent.profile_ref)
                                developer_feedback["behavior_feedback"][parent.individual.individual_id] = {
                                    "confirmed_anomalies": [a for a in profile["anomalies"] if a["status"] == "CONFIRMED"],
                                    "strengths": profile["strengths"], "tradeoffs": profile["tradeoffs"],
                                    "trace": profile["trace"]}
                        offspring = self.developer.generate(generation, parents, prefix, developer_feedback)
                    else:
                        offspring = self.load_offspring(generation, parents, prefix)
                    pool = [a.individual for a in parents] + offspring
                    if len(pool) > 2 * self.cfg.experiment.population_size or len({i.individual_id for i in pool}) != len(pool):
                        raise ContractError("pool must contain at most 2P distinct candidate IDs")
                    if stage == "GENERATION":
                        self.store.pointer(prefix + "/stage.json", {"stage": "TESTING"})
                    if stage == "EVALUATION":
                        suite = ScenarioSuite.model_validate(self.store.read(prefix + "/testing/suite.json"))
                        if (suite.generation != generation or suite.scenario_space_version != self.cfg.scenario_space.version
                                or suite.rubric_version != self.cfg.rubric.rubric_version
                                or len(suite.scenarios) > self.cfg.scenario_space.max_scenarios):
                            raise ContractError("saved scenario suite version/generation mismatch")
                        for scenario in suite.scenarios:
                            self.spec.validate_scenario(scenario)
                        execution = self.executor.load(pool, suite, prefix)
                    else:
                        core = ([] if population else
                                [Scenario.model_validate(s) for s in self.cfg.core_scenarios])
                        old = [Scenario.model_validate(s) for s in previous["suite"]]
                        # Regression flags apply only to the current FIFO queue.
                        regression_ids = {f["scenario_id"] for f in previous["feedback"]}
                        regression = [s for s in old if s.scenario_id in regression_ids]
                        suite = self.tester.build(generation, core, old, regression,
                            previous["coverage"], previous["feedback"], prefix)
                        execution = self.executor.run(pool, suite, prefix)
                        self.store.pointer(prefix + "/stage.json", {"stage": "EVALUATION"})
                    assessments, comparisons, feedback = self.evaluator.evaluate(pool, execution, suite, prefix)
                    selected, report = self.selector.select(generation, assessments, comparisons, bootstrap=generation == 0)
                    covered = [{"scenario_id": s.scenario_id, "content_hash": s.content_hash,
                                "purpose": s.purpose} for s in suite.scenarios]
                    retained_hashes = {s.content_hash for s in suite.scenarios}
                    seed_core = previous["core"] if population else self.cfg.core_scenarios
                    state = {"suite": [s.model_dump() for s in suite.scenarios],
                        "core": [s for s in seed_core if Scenario.model_validate(s).content_hash in retained_hashes],
                        "feedback": feedback, "coverage": {"covered_scenarios": covered}}
                    state_ref = self.store.save(prefix + "/runtime_state.json", state)
                    report_ref = self.store.save(prefix + "/evaluation/selection_report.json",
                        {**report.model_dump(mode="json"), "runtime_state_ref": state_ref})
                    new_population = Population(generation=generation,
                        population_ids=[a.individual.individual_id for a in selected], assessments=selected,
                        elite_ids=report.elite_ids, selection_report_ref=report_ref, config_hash=self.fingerprint)
                    # Memory is an immutable reviewed event and is reconstructible from the
                    # same durable selection transaction after a crash.
                    memory_event = {"generation": generation, "evidence_level": "REVIEWED",
                        "selection_report_ref": report_ref, "sanitized_confirmed_observations": feedback,
                        "assessments": [{"individual_id": a.individual.individual_id,
                            "profile_ref": a.profile_ref,
                            "diagnosis": a.diagnosis.model_dump(mode="json") if a.diagnosis else None}
                            for a in selected],
                        "limits": "Invalid candidates are not behavior-comparable; operators run only in the next generation."}
                    self.store.save(prefix + "/memory_event.json", memory_event)
                    self.store.commit(new_population, self.cfg.experiment.population_size)
                    population = new_population
                    reviewed_memory = (reviewed_memory + [memory_event])[-3:]
                    self.manifest("RUNNING", population)
                return self.manifest("COMPLETED", population)
            except (EvolutionError, OSError, ValueError) as error:
                # Operational/schema/data failures are explicit aborts, not compatibility
                # fallbacks. Programmer bugs retain their traceback and are never hidden.
                self.store.event("RUN_ABORTED", {"category": type(error).__name__, "reason": str(error)})
                self.manifest("RUN_ABORTED", population, str(error))
                raise

    def generate_only(self) -> str:
        with run_lock(self.store):
            self.prepare()
            prefix = "standalone/" + self.store.attempt(0).split("/")[-1]
            self.developer.generate(0, [], prefix, {})
            self.store.save(prefix + "/status.json", {"status": "GENERATED_UNTESTED",
                "note": "All generation outputs preserved; no simulation or evaluation performed, no population committed."})
            return prefix

    def suite_only(self) -> str:
        with run_lock(self.store):
            self.prepare()
            prefix = "standalone/" + self.store.attempt(0).split("/")[-1]
            core = [Scenario.model_validate(s) for s in self.cfg.core_scenarios]
            self.tester.build(0, core, [], [], {}, [], prefix)
            return prefix
