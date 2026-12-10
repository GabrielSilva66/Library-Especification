#!/usr/bin/env python3
"""Executa os proof scores em proofs/ e exibe um resumo limpo das reduções."""
import argparse
from dataclasses import dataclass, field
from pathlib import Path
import re
import shutil
import subprocess
import sys


RE_RED_START = re.compile(r"^\s*red\s+(.*)$")
RE_REDUCE_START = re.compile(r"^-- reduce in [^:]+:\s*(.+?)\s*$")
RE_TIMING = re.compile(r"^\(\d+\.\d+\s+sec\s+for\s+parse,")
RE_DIAGNOSTIC = re.compile(
    r"\[(?:Error|Warning)\]|Caught an exception|\*\* Exiting CafeOBJ",
    re.IGNORECASE,
)


@dataclass
class ExpectedReduction:
    index: int
    line: int
    text: str


@dataclass
class ReductionResult:
    expr: str
    value: str
    diagnostics: list[str] = field(default_factory=list)


def extract_expected_reductions(proof_file: Path) -> list[ExpectedReduction]:
    """Extrai os comandos `red` do arquivo .cafe com número da linha e expressão."""
    expected: list[ExpectedReduction] = []
    lines = proof_file.read_text(encoding="utf-8").splitlines()
    i = 0
    while i < len(lines):
        match = RE_RED_START.match(lines[i])
        if not match:
            i += 1
            continue

        start_line = i + 1
        parts = [match.group(1).strip()]
        while not parts[-1].endswith(".") and i + 1 < len(lines):
            i += 1
            parts.append(lines[i].strip())

        expr_text = " ".join(part for part in parts if part)
        expected.append(
            ExpectedReduction(
                index=len(expected) + 1,
                line=start_line,
                text=expr_text,
            )
        )
        i += 1

    return expected


def parse_cafeobj_output(output: str) -> tuple[list[ReductionResult], list[str]]:
    """Extrai resultados das reduções e associa diagnósticos ao ponto em que ocorreram."""
    results: list[ReductionResult] = []
    pending_diagnostics: list[str] = []
    current_expr: str | None = None
    current_diags: list[str] = []
    last_value: str | None = None

    for raw_line in output.splitlines():
        line = raw_line.strip()
        match = RE_REDUCE_START.match(line)
        if match:
            if current_expr is not None:
                results.append(
                    ReductionResult(
                        expr=current_expr,
                        value=last_value or "<sem resultado>",
                        diagnostics=current_diags,
                    )
                )
            current_expr = match.group(1)
            current_diags = pending_diagnostics
            pending_diagnostics = []
            last_value = None
            continue

        is_diag = bool(RE_DIAGNOSTIC.search(line))

        if current_expr is None:
            if is_diag:
                pending_diagnostics.append(line)
            continue

        if RE_TIMING.match(line):
            results.append(
                ReductionResult(
                    expr=current_expr,
                    value=last_value or "<sem resultado>",
                    diagnostics=current_diags,
                )
            )
            current_expr = None
            current_diags = []
            last_value = None
            continue

        if is_diag:
            current_diags.append(line)
            continue

        # Ignora linhas de trace e metadados para capturar apenas a linha de resultado.
        if (
            line
            and not line.startswith(("1>", "1<", "{", "}", "-- "))
            and not line.startswith("[Leaving CafeOBJ]")
        ):
            last_value = line

    if current_expr is not None:
        results.append(
            ReductionResult(
                expr=current_expr,
                value=last_value or "<sem resultado>",
                diagnostics=current_diags,
            )
        )

    return results, pending_diagnostics


def run_proof_file(
    executable: str,
    root: Path,
    proof_file: Path,
    verbose: bool,
    log_dir: Path | None = None,
    timeout: int = 120,
) -> bool:
    expected_list = extract_expected_reductions(proof_file)
    expected = len(expected_list)
    rel_path = proof_file.relative_to(root)

    try:
        result = subprocess.run(
            [executable, "-batch", str(rel_path)],
            cwd=root,
            text=True,
            encoding="utf-8",
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        print(f"FALHA [{rel_path}]: erro ao executar: {error}", file=sys.stderr)
        return False

    output = result.stdout
    log_path: Path | None = None
    if log_dir is not None:
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / f"{proof_file.stem}.log"
        log_path.write_text(output, encoding="utf-8")

    if verbose:
        print(output)

    reductions, trailing_diagnostics = parse_cafeobj_output(output)
    has_diagnostics = bool(trailing_diagnostics) or any(r.diagnostics for r in reductions)
    passed = sum(
        1 for r in reductions if r.value == "(true):Bool" and not r.diagnostics
    )
    ok = (
        expected > 0
        and result.returncode == 0
        and not has_diagnostics
        and len(reductions) == expected
        and passed == expected
    )

    status = "OK" if ok else "FALHA"
    print(f"=== {rel_path} [{status}: {passed}/{expected}] ===")
    if log_path is not None:
        try:
            display_log = log_path.relative_to(root)
        except ValueError:
            display_log = log_path
        print(f"  [LOG] {display_log}")
    for idx, res in enumerate(reductions, start=1):
        exp = expected_list[idx - 1] if idx <= len(expected_list) else None
        line_info = f" (linha {exp.line})" if exp else ""
        is_pass = res.value == "(true):Bool" and not res.diagnostics
        tag = "PASS" if is_pass else "FAIL"
        print(f"  [{tag}] #{idx}{line_info}: {res.expr} => {res.value}")
        if not is_pass and exp:
            print(f"    Local: {rel_path}:{exp.line}")
        for diag in res.diagnostics:
            print(f"    {diag}")

    if trailing_diagnostics:
        next_idx = len(reductions) + 1
        if next_idx <= expected:
            exp = expected_list[next_idx - 1]
            print(f"  [ERRO] #{next_idx} ({rel_path}:{exp.line}): red {exp.text}")
        else:
            print(f"  [ERRO] Diagnóstico após a última redução ({rel_path}):")
        for diag in trailing_diagnostics:
            print(f"    {diag}")

    if len(reductions) != expected:
        first_missing = len(reductions) + (2 if trailing_diagnostics else 1)
        if first_missing <= expected:
            if first_missing == expected:
                print(f"  [AVISO] Redução #{expected} não foi executada.")
            else:
                print(
                    f"  [AVISO] Reduções #{first_missing}..#{expected} não foram executadas "
                    f"(esperadas {expected}, executadas {len(reductions)})."
                )
        elif not trailing_diagnostics:
            print(f"  [AVISO] Esperadas {expected} reduções, executadas {len(reductions)}.")

    return ok


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "files",
        nargs="*",
        help="arquivos .cafe específicos (padrão: todos os .cafe em proofs/)",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="exibe a saída completa do CafeOBJ (incluindo trace)",
    )
    parser.add_argument(
        "--log-dir",
        type=Path,
        default=None,
        help="diretório onde salvar a saída bruta de cada arquivo .cafe",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=120,
        help="timeout em segundos por arquivo .cafe (padrão: 120)",
    )
    args = parser.parse_args()

    executable = shutil.which("cafeobj") or shutil.which("CafeOBJ")
    if not executable:
        parser.error("CafeOBJ nao encontrado no PATH.")

    root = Path(__file__).resolve().parents[1]
    proofs_dir = root / "proofs"
    log_dir: Path | None = None
    if args.log_dir is not None:
        log_dir = (
            args.log_dir
            if args.log_dir.is_absolute()
            else (Path.cwd() / args.log_dir).resolve()
        )

    if args.files:
        targets = [Path(f).resolve() for f in args.files]
    else:
        targets = sorted(proofs_dir.glob("*.cafe"))

    if not targets:
        print("Nenhum arquivo .cafe encontrado em proofs/.", file=sys.stderr)
        return 1

    all_ok = True
    for target in targets:
        if not run_proof_file(
            executable,
            root,
            target,
            args.verbose,
            log_dir=log_dir,
            timeout=args.timeout,
        ):
            all_ok = False

    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
