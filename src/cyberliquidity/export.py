"""Scenario loading/saving and reproducible result exports (CSV + JSON, optional zip bundle).

A bundle contains, for every run, the exact scenario JSON that was simulated, the full
event ledger, the cash ledger, per-obligation outcomes, blocking records, hourly and
per-service series, and a summary with the result digest. Re-running
``cyberliquidity run <run>/scenario.json`` must reproduce the same digest.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import platform
import zipfile
from collections.abc import Mapping
from importlib import metadata
from pathlib import Path
from typing import Any

from .engine import ENGINE_VERSION, SimulationResult
from .metrics import (
    balance_rows,
    block_rows,
    delay_distribution,
    event_rows,
    hourly_rows,
    ledger_rows,
    obligation_rows,
    service_rows,
    summarize,
)
from .models import DISCLAIMER, Scenario
from .safety import safe_cell

_FIXED_ZIP_TIME = (1980, 1, 1, 0, 0, 0)  # deterministic archives


def load_scenario(path: str | Path) -> Scenario:
    return Scenario.model_validate_json(Path(path).read_text(encoding="utf-8"))


def scenario_json(scenario: Scenario) -> str:
    return scenario.model_dump_json(indent=2) + "\n"


def save_scenario(scenario: Scenario, path: str | Path) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(scenario_json(scenario), encoding="utf-8")


def scenario_digest(scenario: Scenario) -> str:
    canonical = json.dumps(scenario.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def rows_to_csv(rows: list[dict[str, Any]]) -> str:
    """CSV text for a list of rows. Text cells that a spreadsheet would run as a formula are neutralised
    (``safety.safe_cell``), so an exported table is safe to open in Excel, LibreOffice or Google Sheets."""
    buffer = io.StringIO()
    if not rows:
        return ""
    writer = csv.DictWriter(buffer, fieldnames=list(rows[0].keys()), lineterminator="\n")
    writer.writeheader()
    for row in rows:
        writer.writerow({k: ("" if v is None else safe_cell(v)) for k, v in row.items()})
    return buffer.getvalue()


def environment_info() -> dict[str, str]:
    info = {"python": platform.python_version(), "engine_version": ENGINE_VERSION}
    for package in ("cyberliquidity", "pydantic", "streamlit", "plotly", "pandas", "matplotlib"):
        try:
            info[package] = metadata.version(package)
        except metadata.PackageNotFoundError:
            continue
    return info


def run_files(result: SimulationResult, label: str = "") -> dict[str, str]:
    """All export files for one run as ``{filename: text}``."""
    summary = summarize(result)
    summary_doc = {
        "label": label,
        "disclaimer": DISCLAIMER,
        "scenario_id": result.scenario.id,
        "scenario_digest": scenario_digest(result.scenario),
        "results_digest": result.digest(),
        "engine_version": result.engine_version,
        "currency": result.scenario.currency.model_dump(),
        "amounts": "integer minor currency units",
        "effective_disruptions": [d.model_dump(mode="json") for d in result.effective_disruptions],
        "summary": summary,
        "delay_distribution": delay_distribution(result),
    }
    return {
        "scenario.json": scenario_json(result.scenario),
        "summary.json": json.dumps(summary_doc, indent=2, sort_keys=True, default=str) + "\n",
        "obligations.csv": rows_to_csv(obligation_rows(result)),
        "events.csv": rows_to_csv(event_rows(result)),
        "ledger.csv": rows_to_csv(ledger_rows(result)),
        "blocks.csv": rows_to_csv(block_rows(result)),
        "hourly.csv": rows_to_csv(hourly_rows(result)),
        "balances.csv": rows_to_csv(balance_rows(result)),
        "services.csv": rows_to_csv(service_rows(result)),
    }


def export_run(result: SimulationResult, out_dir: str | Path, label: str = "") -> Path:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    for name, text in run_files(result, label).items():
        (out / name).write_text(text, encoding="utf-8")
    return out


def _safe(name: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in name)


def manifest(runs: Mapping[str, SimulationResult], labels: Mapping[str, str] | None = None,
             extra: Mapping[str, Any] | None = None) -> dict[str, Any]:
    return {
        "tool": "CyberLiquidity",
        "disclaimer": DISCLAIMER,
        "environment": environment_info(),
        "amounts": "integer minor currency units",
        "runs": {
            _safe(key): {
                "label": (labels or {}).get(key, key),
                "scenario_id": r.scenario.id,
                "scenario_digest": scenario_digest(r.scenario),
                "results_digest": r.digest(),
                "reproduce": f"cyberliquidity run {_safe(key)}/scenario.json  # prints the results digest",
            }
            for key, r in runs.items()
        },
        **dict(extra or {}),
    }


def bundle_zip(runs: Mapping[str, SimulationResult], labels: Mapping[str, str] | None = None,
               extra_files: Mapping[str, str] | None = None, extra_manifest: Mapping[str, Any] | None = None) -> bytes:
    """A deterministic zip archive with every run's configuration, results and ledgers.

    Two different checks travel with it. *Reproducibility*: re-running a folder's ``scenario.json`` must print
    the results digest recorded in ``manifest.json`` (the digest covers the event and cash ledgers). *Integrity
    of the files themselves*: ``manifest.json`` and ``SHA256SUMS`` list the SHA-256 of every other file in the
    archive, so any edited table (``obligations.csv``, ``summary.json``, ...) can be detected with
    ``sha256sum -c SHA256SUMS`` (or ``shasum -a 256 -c SHA256SUMS``) inside the unpacked folder.
    """
    files: dict[str, str] = {"README.txt": (
        f"{DISCLAIMER}\n\n"
        "Each folder holds one simulation run: scenario.json is the exact input; events.csv is the full event\n"
        "ledger; ledger.csv the cash movements; obligations.csv the per-obligation outcomes; blocks.csv every\n"
        "hour an obligation could not settle with all reasons; hourly.csv, balances.csv and services.csv the\n"
        "time series. Amounts are integer minor currency units.\n\n"
        "Check the whole bundle (from the CyberLiquidity repository, venv active):\n"
        "    cyberliquidity verify <this zip file>\n"
        "It re-runs every folder's scenario.json: both digests must match manifest.json, and every file\n"
        "must be identical to the file a fresh run writes.\n\n"
        "Reproduce one run:\n"
        "    cyberliquidity run <folder>/scenario.json\n"
        "and compare the printed results digest with manifest.json. Or open the app, choose\n"
        "\"Upload your own scenario\", upload <folder>/scenario.json and keep \"Replay this file exactly\".\n\n"
        "Check that no file was changed by accident (inside the unpacked cyberliquidity_bundle folder):\n"
        "    sha256sum -c SHA256SUMS        (Linux)\n"
        "    shasum -a 256 -c SHA256SUMS    (macOS)\n"
        "The list is not a signature: whoever edits a file can recompute it. The verify command also\n"
        "regenerates every run file from its scenario.json, so an edited result table is caught even\n"
        "then. Whether scenario.json is the scenario you expected can only be checked against a\n"
        "scenario digest received separately.\n"
    )}
    for key, result in runs.items():
        folder = _safe(key)
        for name, text in run_files(result, (labels or {}).get(key, key)).items():
            files[f"{folder}/{name}"] = text
    for name, text in (extra_files or {}).items():
        files[name] = text
    sums = {name: hashlib.sha256(text.encode("utf-8")).hexdigest() for name, text in sorted(files.items())}
    files["SHA256SUMS"] = "".join(f"{digest}  {name}\n" for name, digest in sums.items())
    document = manifest(runs, labels, extra_manifest)
    document["files_sha256"] = sums
    files = {"manifest.json": json.dumps(document, indent=2, sort_keys=True) + "\n", **files}

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, text in files.items():
            info = zipfile.ZipInfo(f"cyberliquidity_bundle/{name}", date_time=_FIXED_ZIP_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, text)
    return buffer.getvalue()


MAX_BUNDLE_BYTES = 256 * 2**20  # the archive itself
MAX_BUNDLE_ENTRIES = 5_000
MAX_BUNDLE_FILE_BYTES = 64 * 2**20  # uncompressed size of one file: a check never inflates a "zip bomb"


def bundle_entries(data: bytes) -> dict[str, zipfile.ZipInfo]:
    """The archive's entries by their name inside the bundle folder, refusing archives that are unreasonably large."""
    if len(data) > MAX_BUNDLE_BYTES:
        raise ValueError(f"the archive is larger than {MAX_BUNDLE_BYTES // 2**20} MB")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        infos = archive.infolist()
    if len(infos) > MAX_BUNDLE_ENTRIES:
        raise ValueError(f"the archive has {len(infos):,} entries (at most {MAX_BUNDLE_ENTRIES:,} are checked)")
    too_big = [i.filename for i in infos if i.file_size > MAX_BUNDLE_FILE_BYTES]
    if too_big:
        raise ValueError(f"{too_big[0]} would unpack to more than {MAX_BUNDLE_FILE_BYTES // 2**20} MB")
    return {info.filename.removeprefix("cyberliquidity_bundle/"): info for info in infos}


def verify_bundle(data: bytes) -> list[str]:
    """Problems found when checking a bundle's files against its SHA-256 list (empty list = intact)."""
    problems = []
    try:
        entries = bundle_entries(data)
    except (ValueError, zipfile.BadZipFile) as exc:
        return [f"not checked: {exc}"]
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        names = {name: info.filename for name, info in entries.items()}
        try:
            listed = json.loads(archive.read(names["manifest.json"]).decode("utf-8"))["files_sha256"]
        except (KeyError, ValueError):
            return ["manifest.json has no files_sha256 list (bundles made before version 0.5.0 have none), "
                    "so the files cannot be checked"]
        for name, digest in listed.items():
            if name not in names:
                problems.append(f"{name} is missing")
            elif hashlib.sha256(archive.read(names[name])).hexdigest() != digest:
                problems.append(f"{name} was changed")
        extra = sorted(set(names) - set(listed) - {"manifest.json", "SHA256SUMS"})
        problems.extend(f"{name} is not listed" for name in extra)
    return problems
