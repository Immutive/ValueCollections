#!/usr/bin/env python3
"""Compile-only compatibility diagnostics; never alters or packs product projects."""

from __future__ import annotations

import argparse
import collections
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET


TFMS = ("net8.0", "netstandard2.1", "netstandard2.0", "net48")
PACKAGES = {
    "System.Collections.Immutable": "10.0.0",
    "System.Memory": "4.6.3",
    "Microsoft.Bcl.HashCode": "1.1.1",
    "Microsoft.NETFramework.ReferenceAssemblies": "1.0.3",
}
SCOPE = (
    "Compile feasibility only. Product source bytes are unchanged; production "
    "project imports, analyzers, package validation, and packaging are excluded. "
    "Warnings remain recorded but are not promoted to errors in these isolated "
    "diagnostic projects. No runtime execution or product support is established. "
    "C# 14 with a TFM older than net10.0 is outside Microsoft's documented "
    "language/TFM support pairing, even when compilation succeeds."
)
LANGUAGE_POLICY = "https://learn.microsoft.com/en-us/dotnet/csharp/language-reference/language-versioning"
DIM_SOURCE = """namespace CompatControl;
public interface IAnswer { int GetAnswer() => 42; }
public sealed class Answer : IAnswer { }
public static class Use
{
    public static int Read() => ((IAnswer)new Answer()).GetAnswer();
}
"""
LOWERED_SYNTAX_SOURCE = """namespace CompatControl;
public sealed class Meter
{
    // The field keyword is C# 14 syntax that can lower to an ordinary backing field.
    public int Value
    {
        get;
        set => field = value >= 0 ? value : throw new System.ArgumentOutOfRangeException(nameof(value));
    }
}
public static class Program
{
    public static int Main()
    {
        Meter meter = new() { Value = 37 };
        int[] values = [meter.Value, 2, 3];
        return values[0] + values[1] + values[2] == 42 ? 0 : 1;
    }
}
"""


def run(command: list[str], cwd: Path, timeout: int = 180) -> tuple[int, str, float]:
    start = time.monotonic()
    try:
        result = subprocess.run(
            command, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            encoding="utf-8", errors="replace", timeout=timeout, check=False,
        )
        return result.returncode, result.stdout, round(time.monotonic() - start, 3)
    except subprocess.TimeoutExpired as exc:
        output = exc.stdout or b""
        if isinstance(output, bytes):
            output = output.decode("utf-8", "replace")
        return 124, output + "\nPROBE: command timed out\n", round(time.monotonic() - start, 3)


def git(repo: Path, *args: str) -> str:
    code, output, _ = run(["git", *args], repo, timeout=30)
    return output.strip() if code == 0 else "unavailable"


def cases() -> list[dict]:
    result = [{
        "id": "product_net10.0_base_csharp14", "kind": "product",
        "tfm": "net10.0", "profile": "base", "language": "14.0",
        "expected_to_compile": True,
    }]
    for tfm in TFMS:
        for profile in ("base", "packages"):
            result.append({
                "id": f"product_{tfm}_{profile}_csharp14", "kind": "product",
                "tfm": tfm, "profile": profile, "language": "14.0",
            })
    result.append({
        "id": "product_net8.0_packages_csharp12", "kind": "product",
        "tfm": "net8.0", "profile": "packages", "language": "12.0",
    })
    result.append({
        "id": "product_net9.0_packages_csharp13", "kind": "product",
        "tfm": "net9.0", "profile": "packages", "language": "13.0",
    })
    for tfm in TFMS:
        result.append({
            "id": f"control_dim_{tfm}", "kind": "dim_control",
            "tfm": tfm, "profile": "base", "language": "14.0",
        })
    result.append({
        "id": "control_lowered_csharp14_net48", "kind": "syntax_control",
        "tfm": "net48", "profile": "base", "language": "14.0",
    })
    return result


def package_refs(case: dict) -> dict[str, str]:
    refs = {}
    if case["tfm"] == "net48":
        refs["Microsoft.NETFramework.ReferenceAssemblies"] = PACKAGES["Microsoft.NETFramework.ReferenceAssemblies"]
    if case["profile"] == "packages":
        refs["System.Collections.Immutable"] = PACKAGES["System.Collections.Immutable"]
        if case["tfm"] in ("netstandard2.0", "net48"):
            refs["System.Memory"] = PACKAGES["System.Memory"]
            refs["Microsoft.Bcl.HashCode"] = PACKAGES["Microsoft.Bcl.HashCode"]
    return refs


def make_project(case: dict, work: Path, source_paths: list[Path], output: Path) -> Path:
    directory = work / case["id"]
    directory.mkdir()
    project = ET.Element("Project", Sdk="Microsoft.NET.Sdk")
    props = ET.SubElement(project, "PropertyGroup")
    values = {
        "TargetFramework": case["tfm"], "LangVersion": case["language"],
        "Nullable": "enable", "ImplicitUsings": "enable",
        "EnableDefaultCompileItems": "false", "GenerateDocumentationFile": "false",
        "IsPackable": "false", "EnableNETAnalyzers": "false", "RunAnalyzers": "false",
        "TreatWarningsAsErrors": "false", "Deterministic": "true",
        "EnableSourceControlManagerQueries": "false", "EnableSourceLink": "false",
        "ContinuousIntegrationBuild": "false", "PublishRepositoryUrl": "false",
        "RootNamespace": "Immutive.ValueCollections",
        "AssemblyName": case["id"].replace(".", "_"),
        "ErrorLog": str(output / case["id"] / "compiler.sarif"),
    }
    if case["kind"] == "syntax_control":
        values["OutputType"] = "Exe"
    for key, value in values.items():
        ET.SubElement(props, key).text = value
    includes = ET.SubElement(project, "ItemGroup")
    if case["kind"] == "product":
        for path in source_paths:
            ET.SubElement(includes, "Compile", Include=str(path))
    else:
        control = directory / "Control.cs"
        control.write_text(DIM_SOURCE if case["kind"] == "dim_control" else LOWERED_SYNTAX_SOURCE, encoding="utf-8")
        ET.SubElement(includes, "Compile", Include=str(control))
    refs = package_refs(case)
    if refs:
        items = ET.SubElement(project, "ItemGroup")
        for name, version in refs.items():
            ET.SubElement(items, "PackageReference", Include=name, Version=version, PrivateAssets="all")
    ET.indent(project, space="  ")
    path = directory / "Probe.csproj"
    path.write_text(ET.tostring(project, encoding="unicode") + "\n", encoding="utf-8")
    case["package_references"] = refs
    shutil.copyfile(path, output / case["id"] / "Probe.csproj")
    if case["kind"] != "product":
        shutil.copyfile(control, output / case["id"] / "Control.cs")
    return path


def diagnostics(output: str, work: Path) -> list[dict]:
    records, seen = [], set()
    pattern = re.compile(r"\b(error|warning)\s+([A-Z]+\d+)\s*:\s*(.*)")
    for line in output.splitlines():
        match = pattern.search(line)
        if not match:
            continue
        location = line[:match.start()].strip().removesuffix(":").strip()
        location = location.replace(str(work), "<probe>")
        message = re.sub(r"\s+\[[^\[\]]+\.csproj\]$", "", match.group(3)).strip()
        record = {"severity": match.group(1), "code": match.group(2), "location": location, "message": message}
        key = tuple(record.values())
        if key not in seen:
            seen.add(key)
            records.append(record)
    return records


def resolved_packages(project: Path) -> dict:
    assets = project.parent / "obj" / "project.assets.json"
    if not assets.exists():
        return {}
    data = json.loads(assets.read_text(encoding="utf-8"))
    return {
        "libraries": {name: value.get("type") for name, value in data.get("libraries", {}).items()},
        "compile_assets": {
            target: {name: list(value.get("compile", {})) for name, value in libraries.items()}
            for target, libraries in data.get("targets", {}).items()
        },
    }


def markdown(report: dict) -> str:
    lines = ["# Framework compatibility compile probe", "", SCOPE, "",
             f"Source commit: `{report['git_head']}`", "",
             f"Source files: {len(report['source_sha256'])}; all probe copies byte-identical.", "",
             f"Language policy: {LANGUAGE_POLICY}", "",
             "| Case | TFM | C# | Result | Unique errors | Error codes |",
             "| --- | --- | --- | --- | ---: | --- |"]
    for case in report["cases"]:
        errors = [item for item in case.get("diagnostics", []) if item["severity"] == "error"]
        codes = ", ".join(sorted({item["code"] for item in errors})) or "—"
        lines.append(f"| {case['id']} | {case['tfm']} | {case['language']} | {case['status']} | {len(errors)} | {codes} |")
    lines += ["", "## Interpretation", "",
              "- `compiled` means this isolated project compiled, not that the full product or runtime is supported.",
              "- `compile_failed` is an observed diagnostic result, not a probe infrastructure failure.",
              "- `restore_failed`, `build_infrastructure_failed`, or `timed_out` leaves that measurement incomplete.",
              "- net48 base cases include reference assemblies so a missing targeting pack does not obscure diagnostics.",
              "- Package versions are pinned for reproducibility; they are not a final production dependency recommendation.",
              "- No product source is transformed; no polyfills are injected. No tests, pack, publish, or runtime execution occurs.",
              "- The net10.0 / C# 14 product baseline validates the isolated diagnostic project setup. Its failure marks the measurement incomplete and fails the probe.",
              "- Existing main CI remains the full product quality gate; the isolated baseline is not a replacement.", ""]
    for case in report["cases"]:
        errors = [item for item in case.get("diagnostics", []) if item["severity"] == "error"]
        if not errors:
            continue
        lines += [f"## {case['id']}", ""]
        seen_codes = set()
        for item in errors:
            if item["code"] in seen_codes:
                continue
            seen_codes.add(item["code"])
            message = item["message"].replace("`", "'")
            lines.append(f"- **{item['code']}**: {message} (`{item['location']}`)")
        lines.append("")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--output", type=Path, default=Path("artifacts/compatibility"))
    parser.add_argument("--plan", action="store_true", help="Generate and validate projects without invoking dotnet.")
    args = parser.parse_args()
    repo = args.repo_root.resolve()
    source = repo / "src" / "Immutive.ValueCollections"
    paths = sorted(p for p in source.rglob("*.cs") if not {"bin", "obj"}.intersection(p.relative_to(source).parts))
    if not paths:
        parser.error(f"No product C# source files found at {source}")
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    report = {
        "schema": 1, "scope": SCOPE, "language_policy_url": LANGUAGE_POLICY,
        "started_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "git_head": git(repo, "rev-parse", "HEAD"),
        "git_status": git(repo, "status", "--porcelain=v1"),
        "product_source_directory": "src/Immutive.ValueCollections",
        "source_sha256": {str(p.relative_to(repo)): hashlib.sha256(p.read_bytes()).hexdigest() for p in paths},
        "runtime_execution": "not_performed", "cases": cases(),
    }
    if not args.plan:
        if shutil.which("dotnet") is None:
            parser.error("dotnet SDK is required; use --plan for project generation only")
        sdk_code, sdk_info, _ = run(["dotnet", "--info"], repo, timeout=30)
        (output / "dotnet-info.txt").write_text(sdk_info, encoding="utf-8")
        if sdk_code:
            parser.error("dotnet --info failed; see dotnet-info.txt")
    incomplete = False
    with tempfile.TemporaryDirectory(prefix="valuecollections-compat-", dir=os.environ.get("RUNNER_TEMP")) as temporary:
        work = Path(temporary)
        copied = []
        for path in paths:
            target = work / "source" / path.relative_to(source)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
            if target.read_bytes() != path.read_bytes():
                raise RuntimeError(f"Source copy mismatch: {path.name}")
            copied.append(target)
        properties = [
            "-p:ImportDirectoryBuildProps=false", "-p:ImportDirectoryBuildTargets=false",
            "-p:EnableSourceControlManagerQueries=false", "-p:EnableSourceLink=false",
        ]
        for case in report["cases"]:
            directory = output / case["id"]
            directory.mkdir(exist_ok=True)
            project = make_project(case, work, copied, output)
            ET.parse(project)  # Validate the generated XML before invoking MSBuild.
            if args.plan:
                case["status"] = "planned_not_run"
                continue
            restore = ["dotnet", "restore", str(project), "--nologo", "--verbosity", "minimal", *properties]
            code, log, elapsed = run(restore, repo)
            (directory / "restore.log").write_text(log, encoding="utf-8")
            case.update(restore_exit_code=code, restore_seconds=elapsed)
            case["resolved_packages"] = resolved_packages(project)
            if code:
                case["status"] = "timed_out" if code == 124 else "restore_failed"
                case["diagnostics"] = diagnostics(log, work)
                incomplete = True
            else:
                build = ["dotnet", "build", str(project), "-c", "Release", "--no-restore", "--nologo",
                         "--verbosity", "minimal", "-m:1", "-nr:false", *properties]
                code, build_log, elapsed = run(build, repo)
                (directory / "build.log").write_text(build_log, encoding="utf-8")
                case.update(build_exit_code=code, build_seconds=elapsed)
                case["diagnostics"] = diagnostics(log + "\n" + build_log, work)
                compiler_errors = any(d["severity"] == "error" and d["code"].startswith("CS") for d in case["diagnostics"])
                if code == 0:
                    case["status"] = "compiled"
                elif code == 124:
                    case["status"] = "timed_out"
                    incomplete = True
                elif compiler_errors:
                    case["status"] = "compile_failed"
                else:
                    case["status"] = "build_infrastructure_failed"
                    incomplete = True
            if case.get("expected_to_compile"):
                case["baseline_validation"] = "passed" if case["status"] == "compiled" else "failed"
                if case["baseline_validation"] == "failed":
                    incomplete = True
            counts = collections.Counter(d["code"] for d in case.get("diagnostics", []) if d["severity"] == "error")
            print(f"{case['id']}: {case['status']} ({dict(counts)})", flush=True)
            # Preserve a checkpoint even if a later command encounters an infrastructure failure.
            (output / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    report["finished_utc"] = dt.datetime.now(dt.timezone.utc).isoformat()
    report["measurement_complete"] = not (incomplete or args.plan)
    (output / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    summary = markdown(report)
    (output / "summary.md").write_text(summary, encoding="utf-8")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as stream:
            stream.write(summary + "\n")
    print(f"Report: {output / 'summary.md'}")
    return 1 if incomplete else 0


if __name__ == "__main__":
    sys.exit(main())
