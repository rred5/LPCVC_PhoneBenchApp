"""Build a job's output files in the harness's formats.

Files:

- `job.json`      — the job, its settings, images and prompts
- `runs.csv`      — one row per run, harness column names; for a multi-turn
                    prompt, the response and metrics are the first turn's
- `turns.csv`     — one row per turn, when the job has a multi-turn prompt
- `summary.json`  — mean and SD per model, compute unit and prompt, with warnings
- `accuracy.json` — scores for labeled images, when the job has any, with warnings
                    (blank-image replies, identical replies, token-limit cut-offs, throttling)
- `runs/<run_id>.json` — each run's raw report, when `save_raw_result` is on
- `outputs.zip`   — all of the above

They are built from the database whenever someone asks, so they are always
current. Local mode also writes them to `<data>/jobs/<job_id>/outputs/` when
a job finishes.
"""

import csv
from datetime import datetime
import io
import json
from pathlib import Path
import re
import statistics
import zipfile

from .config import Config
from .scoring import score
from .settings import METRICS, turns
from .store import Store

OUTPUT_FILES = ("job.json", "runs.csv", "turns.csv", "summary.json", "accuracy.json", "outputs.zip")
STATUS_WORDS = {"completed": "passed", "error": "failed", "cancelled": "cancelled", "pending": "not_run"}
DEVICE_FIELDS = (
    "load_ms", "warm", "battery_c", "thermal_status", "free_memory_mb",
    "framework", "framework_version", "runtime", "compute_unit",
)
RUN_FIELDS = ("stop_reason", "truncated")
# Android's PowerManager thermal states at which the phone throttles.
THROTTLED = ("moderate", "severe", "critical", "emergency", "shutdown")
# "a solid, uniform grey field", "a blank image": the model saw nothing.
BLANK_PATTERN = re.compile(
    r"\b(?:blank|solid|uniform|plain|featureless|empty)\b[^.\n]{0,40}?\b(?:gr[ae]y|black|white|image|field|background|frame|colou?r)\b"
    r"|\bno (?:discernible|visible|identifiable) (?:objects|content|features|details)\b"
)
SCORE_FIELDS = (
    "expected_label", "predicted_label", "classification_valid", "classification_correct",
    "diagnostic_label", "diagnostic_valid", "diagnostic_correct",
    "binary_label", "binary_expected", "binary_correct",
)


def outputs_dir(cfg: Config, job_id: str) -> Path:
    return cfg.jobs_dir / job_id / "outputs"


def _elapsed(result: dict) -> float | None:
    try:
        started = datetime.fromisoformat(result["started_at"])
        finished = datetime.fromisoformat(result["finished_at"])
    except (KeyError, TypeError, ValueError):
        return None
    return round((finished - started).total_seconds(), 2)


def _metric_values(result: dict, metrics: list[str]) -> dict:
    raw = result.get("metrics") or {}
    values = {}
    for metric in metrics:
        if metric == "reported_total_tokens":
            prompt, generated = raw.get("prompt_tokens"), raw.get("generated_tokens")
            values[metric] = prompt + generated if prompt is not None and generated is not None else None
        else:
            values[metric] = raw.get(metric)
    return values


def _stop_fields(result: dict, max_tokens: int) -> dict:
    """How generation ended; `truncated` when it hit the token limit, so a verdict may be cut off."""
    raw = result.get("metrics") or {}
    reason, generated = raw.get("stop_reason"), raw.get("generated_tokens")
    if not raw:
        return {"stop_reason": None, "truncated": None}
    truncated = (reason is not None and reason != "eos") or (generated is not None and generated >= max_tokens)
    return {"stop_reason": reason, "truncated": truncated}


def collect(store: Store, job_id: str) -> tuple[dict, list[dict]]:
    """Read a job and build one row per run, in the order the runs happened."""
    with store.read() as db:
        job = dict(db.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone())
        images = {row["image_id"]: dict(row) for row in db.execute("SELECT * FROM job_images WHERE job_id = ? ORDER BY position", (job_id,))}
        prompts = {row["prompt_id"]: dict(row) for row in db.execute("SELECT * FROM prompts WHERE job_id = ? ORDER BY position", (job_id,))}
        runs = [
            dict(row)
            for row in db.execute(
                "SELECT runs.*, units.position AS unit_position FROM runs JOIN units ON units.unit_id = runs.unit_id"
                " WHERE runs.job_id = ?",
                (job_id,),
            )
        ]
    settings = json.loads(job["settings_json"])
    output = settings["output"]
    runs.sort(key=lambda run: (run["reported_at"] is None, run["reported_at"] or 0, run["unit_position"], run["position"]))
    rows = []
    for sequence, run in enumerate(runs, start=1):
        result = json.loads(run["result_json"]) if run["result_json"] else {}
        image = images[run["image_id"]]
        row = {
            "sequence": sequence,
            "run_id": run["run_id"],
            "model": run["model"],
            "backend": run["backend"],
            "mode": settings["run"]["mode"],
            "image": image["name"],
            "label": image["label"],
            "prompt": prompts[run["prompt_id"]]["position"] + 1,
            "repetition": run["repetition"],
            "turns": len(turns(settings["run"]["prompts"][prompts[run["prompt_id"]]["position"]])),
            "status": STATUS_WORDS[run["status"]],
            **_metric_values(result, output["metrics"]),
            **_stop_fields(result, settings["run"]["max_tokens"]),
            **{field: result.get(field) for field in DEVICE_FIELDS},
            "started_utc": result.get("started_at"),
            "finished_utc": result.get("finished_at"),
            "elapsed_s": _elapsed(result),
            "error": run["error"] or result.get("error"),
            "_raw": result,
        }
        if output["save_response"]:
            row["response"] = result.get("response")
        if image["label"] and run["status"] == "completed":
            row.update(score(result.get("response") or "", image["label"]))
        rows.append(row)
    job["settings"] = settings
    job["images"] = [
        {key: image[key] for key in ("name", "label", "sha256", "source_sha256", "width", "height", "bytes")}
        for image in images.values()
    ]
    job["prompts"] = list(settings["run"]["prompts"])
    return job, rows


def _mean_sd(values: list[float]) -> tuple[float | None, float | None]:
    return (
        statistics.mean(values) if values else None,
        statistics.stdev(values) if len(values) > 1 else None,
    )


def warnings(group: list[dict]) -> list[str]:
    """Reasons a group's numbers may not mean what they seem; empty when nothing stands out."""
    found = []
    passed = [row for row in group if row["status"] == "passed"]
    responses = [row["_raw"].get("response") or "" for row in passed]
    blank = sum(bool(BLANK_PATTERN.search(text.lower())) for text in responses)
    if blank >= 2 and blank * 2 >= len(passed):
        found.append(
            f"{blank} of {len(passed)} responses describe a blank or uniform image: "
            "the model may not be seeing the images, so its accuracy is not meaningful"
        )
    images = {row["image"] for row in passed}
    if len(images) > 1 and len({" ".join(text.lower().split()) for text in responses}) == 1:
        found.append(f"All {len(passed)} responses are identical across {len(images)} different images")
    truncated = sum(row.get("truncated") is True for row in group)
    if truncated:
        found.append(f"{truncated} of {len(group)} runs hit the token limit; their verdicts may be cut off")
    hot = [row for row in group if row.get("thermal_status") in THROTTLED]
    if hot:
        worst = max((row["thermal_status"] for row in hot), key=THROTTLED.index)
        found.append(f"{len(hot)} of {len(group)} runs ended with the phone throttling (up to {worst}); speed numbers may be low")
    return found


def summarize(rows: list[dict], metrics: list[str]) -> list[dict]:
    groups: dict[tuple, list[dict]] = {}
    for row in rows:
        groups.setdefault((row["model"], row["backend"], row["prompt"]), []).append(row)
    summaries = []
    for (model, backend, prompt), group in groups.items():
        attempted = [row for row in group if row["status"] in ("passed", "failed")]
        passed = [row for row in attempted if row["status"] == "passed"]
        summary = {
            "model": model, "backend": backend, "prompt": prompt,
            "attempted": len(attempted), "passed": len(passed), "failed": len(attempted) - len(passed),
        }
        for metric in metrics:
            mean, sd = _mean_sd([row[metric] for row in passed if row.get(metric) is not None])
            summary[f"mean_{metric}"], summary[f"sd_{metric}"] = mean, sd
        summary["truncated"] = sum(row.get("truncated") is True for row in group)
        summary["warnings"] = warnings(group)
        summaries.append(summary)
    return summaries


def _rate(numerator: int, denominator: int) -> float | None:
    return numerator / denominator if denominator else None


def _accuracy_counts(rows: list[dict]) -> dict:
    attempted = len(rows)
    strict_valid = sum(bool(row.get("classification_valid")) for row in rows)
    strict_correct = sum(bool(row.get("classification_correct")) for row in rows)
    lenient_parsed = sum(bool(row.get("diagnostic_valid")) for row in rows)
    lenient_correct = sum(bool(row.get("diagnostic_correct")) for row in rows)
    binary_correct = sum(bool(row.get("binary_correct")) for row in rows)
    return {
        "attempted": attempted,
        "strict_valid": strict_valid,
        "strict_correct": strict_correct,
        "strict_accuracy": _rate(strict_correct, attempted),
        "lenient_parsed": lenient_parsed,
        "lenient_correct": lenient_correct,
        "lenient_accuracy": _rate(lenient_correct, attempted),
        "binary_correct": binary_correct,
        "binary_accuracy": _rate(binary_correct, attempted),
    }


def accuracy(rows: list[dict]) -> dict | None:
    """Scores per model, compute unit and prompt, overall and by label; None if nothing is labeled."""
    labeled = [row for row in rows if row["label"] and row["status"] in ("passed", "failed")]
    if not labeled:
        return None
    groups: dict[tuple, list[dict]] = {}
    for row in labeled:
        groups.setdefault((row["model"], row["backend"], row["prompt"]), []).append(row)
    result = []
    for (model, backend, prompt), group in groups.items():
        by_label = {}
        for row in group:
            by_label.setdefault(row["label"], []).append(row)
        result.append(
            {
                "model": model, "backend": backend, "prompt": prompt,
                **_accuracy_counts(group),
                "by_label": {label: _accuracy_counts(items) for label, items in sorted(by_label.items())},
                "warnings": warnings(group),
            }
        )
    return {
        "note": "A failed run counts as attempted and incorrect. Strict needs a bare "
        '{"classification": ...} object; lenient reads a verdict from prose; binary is real vs manipulated. '
        "Check each group's warnings before quoting its numbers.",
        "groups": result,
    }


TURN_COLUMNS = ("sequence", "run_id", "model", "backend", "image", "label", "prompt", "repetition", "turn", "status")


def turn_rows(rows: list[dict], metrics: list[str], save_response: bool, max_tokens: int) -> list[dict]:
    """One row per turn of each multi-turn run; a turn the phone never reached has no row."""
    result = []
    for row in rows:
        if row["turns"] < 2:
            continue
        for number, turn in enumerate(row["_raw"].get("turns") or [], start=1):
            result.append(
                {
                    **{key: row[key] for key in TURN_COLUMNS if key in row},
                    "turn": number,
                    "status": "failed" if turn.get("error") else "passed",
                    **_metric_values(turn, metrics),
                    **_stop_fields(turn, max_tokens),
                    **({"response": turn.get("response")} if save_response else {}),
                    "error": turn.get("error"),
                }
            )
    return result


def _csv_bytes(rows: list[dict], columns: list[str]) -> bytes:
    text = io.StringIO(newline="")
    writer = csv.DictWriter(text, fieldnames=columns, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(rows)
    return text.getvalue().encode("utf-8-sig")


def _json_bytes(value) -> bytes:
    return (json.dumps(value, indent=2) + "\n").encode("utf-8")


def build_files(store: Store, job_id: str) -> dict[str, bytes]:
    """Every output file of a job, by name; safe to call while the job is running."""
    job, rows = collect(store, job_id)
    output = job["settings"]["output"]
    files = {"job.json": _json_bytes({key: value for key, value in job.items() if key != "settings_json"})}
    if output["save_csv"]:
        scored = any("binary_correct" in row for row in rows)
        columns = [
            "sequence", "run_id", "model", "backend", "mode", "image", "label", "prompt", "repetition", "turns", "status",
            *output["metrics"], *RUN_FIELDS, *DEVICE_FIELDS, "started_utc", "finished_utc", "elapsed_s",
            *(["response"] if output["save_response"] else []), "error",
            *(SCORE_FIELDS if scored else ()),
        ]
        files["runs.csv"] = _csv_bytes(rows, columns)
        if any(row["turns"] > 1 for row in rows):
            turn_columns = [*TURN_COLUMNS, *output["metrics"], *RUN_FIELDS, *(["response"] if output["save_response"] else []), "error"]
            max_tokens = job["settings"]["run"]["max_tokens"]
            files["turns.csv"] = _csv_bytes(turn_rows(rows, output["metrics"], output["save_response"], max_tokens), turn_columns)
    if output["save_summary"]:
        files["summary.json"] = _json_bytes(summarize(rows, output["metrics"]))
    scores = accuracy(rows)
    if scores is not None:
        files["accuracy.json"] = _json_bytes(scores)
    if output["save_raw_result"]:
        for row in rows:
            if row["_raw"]:
                files[f"runs/{row['run_id']}.json"] = _json_bytes(row["_raw"])
    return files


def zip_files(files: dict[str, bytes], folder: str) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(f"{folder}/{name}", data)
    return buffer.getvalue()


def write_outputs(store: Store, cfg: Config, job_id: str) -> Path:
    """(Re)write a job's output files under the local data folder."""
    folder = outputs_dir(cfg, job_id)
    for name, data in build_files(store, job_id).items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_bytes(data)
        temporary.replace(path)
    return folder
