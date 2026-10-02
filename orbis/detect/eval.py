"""
The detector eval: call-site recall, precision and model-resolution rate
against labeled repositories.

  python -m orbis.detect.eval [FIXTURES] [--json] [--corrections]

A fixture is a directory holding repo/ (the code) and labels.yaml:

  description: ...
  negative: false        # true: a self-hosted or LLM-free repo; it must yield no frontier call site
  call_sites:            # every frontier call site, at the line its call starts on
    - {file: app/llm.py, line: 9, provider: openai, model: gpt-4o-mini}   # model: null if the code can't say
  engines: [...]         # informational

Only frontier call sites are scored; dependency, config and engine findings
support them. A detection matches a label on file, line and provider.

  recall            matched labels / labels
  precision         matched detections / frontier call-site detections
  model resolution  matched labels whose detection has exactly the labeled
                    model / matched labels that name a model
  negatives clean   negative repos with no frontier call site / negative repos

--corrections also replays the detector test cases saved from customers'
corrections (orbis.platform.discovery), read through ORBIS_DATABASE_URL and
ORBIS_OBJECT_STORE. Each reruns the scan on the source snapshot it was made
against and checks the corrected expectation.
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from orbis.detect.model import Finding, Layer, Provider
from orbis.detect.scan import ScanResult, scan

DEFAULT_FIXTURES = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "detect"


@dataclass(frozen=True)
class Label:
    file: str
    line: int
    provider: Provider
    model: str | None


@dataclass
class Fixture:
    name: str
    root: Path
    description: str
    negative: bool
    call_sites: list[Label]
    engines: list[dict] = field(default_factory=list)


def load_fixtures(directory: Path = DEFAULT_FIXTURES) -> list[Fixture]:
    fixtures = []
    for labels in sorted(Path(directory).glob("*/labels.yaml")):
        data = yaml.safe_load(labels.read_text()) or {}
        fixtures.append(Fixture(
            name=labels.parent.name, root=labels.parent / "repo", description=data.get("description", ""),
            negative=bool(data.get("negative", False)),
            call_sites=[Label(c["file"], int(c["line"]), Provider(c["provider"]), c.get("model"))
                        for c in data.get("call_sites", [])],
            engines=data.get("engines", []),
        ))
    return fixtures


@dataclass
class RepoScore:
    name: str
    negative: bool
    labels: int
    detections: int  # frontier call sites detected
    matched: int
    missed: list[Label]
    false_positives: list[Finding]
    models_labeled: int
    models_correct: int
    wrong_models: list[tuple[Label, str | None]]
    engines: list[Finding]

    @property
    def clean(self) -> bool:
        return self.detections == 0


def frontier_call_sites(result: ScanResult) -> list[Finding]:
    return [f for f in result.findings if f.layer is Layer.CALL_SITE and f.frontier]


def score(fixture: Fixture, result: ScanResult) -> RepoScore:
    detected = frontier_call_sites(result)
    by_key = {(f.file, f.line, f.provider): f for f in detected}
    matched = [(label, by_key[(label.file, label.line, label.provider)]) for label in fixture.call_sites
               if (label.file, label.line, label.provider) in by_key]
    used = {(f.file, f.line, f.provider) for _, f in matched}
    with_model = [(label, f) for label, f in matched if label.model]
    return RepoScore(
        name=fixture.name, negative=fixture.negative, labels=len(fixture.call_sites), detections=len(detected),
        matched=len(matched),
        missed=[label for label in fixture.call_sites if (label.file, label.line, label.provider) not in by_key],
        false_positives=[f for f in detected if (f.file, f.line, f.provider) not in used],
        models_labeled=len(with_model), models_correct=sum(1 for label, f in with_model if f.model == label.model),
        wrong_models=[(label, f.model) for label, f in with_model if f.model != label.model],
        engines=[f for f in result.findings if f.layer is Layer.ENGINE],
    )


@dataclass
class Report:
    repos: list[RepoScore]
    ruleset_version: str
    semgrep_version: str

    def _ratio(self, numerator: int, denominator: int) -> float:
        return numerator / denominator if denominator else 1.0

    @property
    def recall(self) -> float:
        return self._ratio(sum(r.matched for r in self.repos), sum(r.labels for r in self.repos))

    @property
    def precision(self) -> float:
        return self._ratio(sum(r.matched for r in self.repos), sum(r.detections for r in self.repos))

    @property
    def model_resolution(self) -> float:
        return self._ratio(sum(r.models_correct for r in self.repos), sum(r.models_labeled for r in self.repos))

    @property
    def negatives(self) -> tuple[int, int]:
        negative = [r for r in self.repos if r.negative]
        return sum(1 for r in negative if r.clean), len(negative)

    def to_dict(self) -> dict:
        clean, negatives = self.negatives
        return {
            "ruleset_version": self.ruleset_version, "semgrep_version": self.semgrep_version,
            "call_site_recall": round(self.recall, 4), "precision": round(self.precision, 4),
            "model_resolution": round(self.model_resolution, 4), "negatives_clean": [clean, negatives],
            "repos": [{
                "name": r.name, "negative": r.negative, "labels": r.labels, "detections": r.detections,
                "matched": r.matched, "models": [r.models_correct, r.models_labeled],
                "missed": [vars(m) | {"provider": m.provider.value} for m in r.missed],
                "false_positives": [f.to_dict() for f in r.false_positives],
                "wrong_models": [{"file": label.file, "line": label.line, "expected": label.model, "got": got}
                                 for label, got in r.wrong_models],
            } for r in self.repos],
        }

    def text(self) -> str:
        lines = [f"Orbis detector eval: {self.ruleset_version}, semgrep {self.semgrep_version}, {len(self.repos)} repos",
                 "", f"{'repo':<26}{'labels':>7}{'found':>7}{'matched':>9}{'missed':>8}{'extra':>7}  models"]
        for r in self.repos:
            models = ("clean" if r.clean else "FLAGGED") if r.negative else f"{r.models_correct}/{r.models_labeled}"
            lines.append(f"{r.name + (' (negative)' if r.negative else ''):<26}{r.labels:>7}{r.detections:>7}"
                         f"{r.matched:>9}{len(r.missed):>8}{len(r.false_positives):>7}  {models}")
        matched, labels = sum(r.matched for r in self.repos), sum(r.labels for r in self.repos)
        detections = sum(r.detections for r in self.repos)
        correct, labeled = sum(r.models_correct for r in self.repos), sum(r.models_labeled for r in self.repos)
        clean, negatives = self.negatives
        lines += ["", f"Call-site recall   {matched}/{labels} = {self.recall:.1%}",
                  f"Precision          {matched}/{detections} = {self.precision:.1%}",
                  f"Model resolution   {correct}/{labeled} = {self.model_resolution:.1%}",
                  f"Negatives clean    {clean}/{negatives}"]
        for r in self.repos:
            lines += [f"  missed  {r.name}: {m.file}:{m.line} {m.provider.value} {m.model}" for m in r.missed]
            lines += [f"  extra   {r.name}: {f.file}:{f.line} {f.provider.value} {f.model} ({f.evidence[0]})"
                      for f in r.false_positives]
            lines += [f"  model   {r.name}: {label.file}:{label.line} expected {label.model}, got {got}"
                      for label, got in r.wrong_models]
        return "\n".join(lines)


def evaluate(fixtures: list[Fixture], semgrep_binary: str = "semgrep") -> Report:
    scores, versions = [], ("", "")
    for fixture in fixtures:
        result = scan(fixture.root, repo_name=fixture.name, semgrep_binary=semgrep_binary)
        versions = (result.ruleset_version, result.semgrep_version)
        scores.append(score(fixture, result))
    return Report(scores, *versions)


# --- detector test cases from corrections ----------------------------------------------

@dataclass(frozen=True)
class CorrectionCase:
    """A saved correction: at file:line, the detector said `detected`; a person said `expected`.

    expected None means "nothing of this layer from that provider should be here" (a rejected detection);
    otherwise a finding of `layer` at file:line with expected["provider"], and expected["model"] when given.
    """
    id: str
    root: Path  # the source snapshot, materialized
    file: str
    line: int
    layer: str
    expected: dict | None
    detected: dict | None


def check_case(case: CorrectionCase, result: ScanResult) -> tuple[bool, str]:
    here = [f for f in result.findings if f.file == case.file and f.line == case.line and f.layer.value == case.layer]
    if case.expected is None:
        rejected = (case.detected or {}).get("provider")
        offending = [f for f in here if f.provider.value == rejected]
        return not offending, (f"still detected: {offending[0].provider.value} {offending[0].model}" if offending
                               else "the rejected detection is gone")
    want_provider, want_model = case.expected.get("provider"), case.expected.get("model")
    for f in here:
        if f.provider.value == want_provider and (not want_model or f.model == want_model) and (
                not case.expected.get("service") or f.service == case.expected["service"]):
            return True, f"detected {f.provider.value} {f.model}"
    got = ", ".join(f"{f.provider.value} {f.model}" for f in here) or "nothing"
    return False, f"expected {want_provider} {want_model or ''}".strip() + f", got {got}"


def replay(cases: list[CorrectionCase], semgrep_binary: str = "semgrep") -> list[tuple[CorrectionCase, bool, str]]:
    results, scans = [], {}
    for case in cases:
        if case.root not in scans:
            scans[case.root] = scan(case.root, semgrep_binary=semgrep_binary)
        passed, detail = check_case(case, scans[case.root])
        results.append((case, passed, detail))
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m orbis.detect.eval", description="Score the detectors.")
    parser.add_argument("fixtures", nargs="?", type=Path, default=DEFAULT_FIXTURES, help="labeled fixture repos")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    parser.add_argument("--corrections", action="store_true",
                        help="also replay the test cases saved from corrections (ORBIS_DATABASE_URL)")
    parser.add_argument("--semgrep", default="semgrep", help="the Semgrep binary (default: semgrep on PATH)")
    args = parser.parse_args(argv)

    report = evaluate(load_fixtures(args.fixtures), args.semgrep)
    replayed = []
    if args.corrections:
        from orbis.platform.discovery import (
            correction_cases,  # needs the platform's database
        )

        with tempfile.TemporaryDirectory(prefix="orbis-eval-") as workdir:
            replayed = replay(correction_cases(Path(workdir)), args.semgrep)
    if args.json:
        out = report.to_dict()
        if args.corrections:
            out["corrections"] = [{"id": c.id, "file": c.file, "line": c.line, "passed": ok, "detail": detail}
                                  for c, ok, detail in replayed]
        print(json.dumps(out, indent=2))
    else:
        print(report.text())
        if args.corrections:
            passed = sum(1 for _, ok, _ in replayed if ok)
            print(f"\nCorrection test cases  {passed}/{len(replayed)} pass")
            for c, ok, detail in replayed:
                print(f"  {'pass' if ok else 'FAIL'}  {c.file}:{c.line} ({c.layer}): {detail}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
