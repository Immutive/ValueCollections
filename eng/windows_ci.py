"""同一の Windows ジョブで、検証済みパッケージの独立した利用例を実行する。"""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]


def run(name, *args):
    start = time.monotonic()
    print(f"+ {name}: python {' '.join(args)}", flush=True)
    result = subprocess.run([sys.executable, *args], cwd=ROOT)
    print(f"{name}: exit={result.returncode}, elapsed={time.monotonic() - start:.3f}s", flush=True)
    return result.returncode


def main():
    # 復元先・ビルド先は各コマンドの専用領域。失敗時も両方の終了を待ってから証拠を収集する。
    with ThreadPoolExecutor(max_workers=2) as workers:
        framework = workers.submit(run, "Framework", "eng/validate.py", "--legacy")
        aot = workers.submit(run, "trim/AOT", "eng/check_aot.py", "artifacts",
                             "--candidate-report", "artifacts/verification.json", "--rid", "win-x64")
        codes = framework.result(), aot.result()
    return int(any(codes))


if __name__ == "__main__":
    import json

    baseline = None
    for i, mode in enumerate("BAAB", 1):
        start = time.monotonic()
        if mode == "A":
            code = run("Framework", "eng/validate.py", "--legacy") or run(
                "trim/AOT", "eng/check_aot.py", "artifacts", "--candidate-report",
                "artifacts/verification.json", "--rid", "win-x64")
        else:
            code = main()
        if code:
            raise SystemExit(code)
        duration = time.monotonic() - start
        report = json.loads((ROOT / "artifacts/legacy-verification.json").read_text(encoding="utf-8"))
        key = (report["package_sha256"], report["commit"], report["consumer"]["contract_checks"],
               report["consumer"]["analyzer"], report["tests"]["counters"])
        if baseline is None:
            baseline = key
        if key != baseline or report["status"] != "passed":
            raise RuntimeError("同じ候補の検査結果が一致しません")
        # 各回の TRX と報告をまとめて保存。通常の検証先には最後の並列実行だけを残す。
        if i < 4:
            home = ROOT / "artifacts"
            archive = home / "cycle-evidence" / str(i) / "artifacts"
            archive.mkdir(parents=True)
            for filename in ("legacy-test-results", "legacy-verification.json"):
                (home / filename).rename(archive / filename)
        print(f"CYCLE14 {i} {mode} {duration:.3f} {key[0]}", flush=True)
