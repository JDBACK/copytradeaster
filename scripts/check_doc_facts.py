"""Static facts gate: standing docs claims vs countable repo truth (stdlib only).

Usage: uv run python scripts/check_doc_facts.py
Exit 0 when every probe passes; exit 1 listing failures as file:line.
"""

from __future__ import annotations

import ast
import importlib.util
import re
from pathlib import Path

try:
    import check_doc_links
except ImportError:
    _spec = importlib.util.spec_from_file_location(
        "check_doc_links", Path(__file__).resolve().parent / "check_doc_links.py"
    )
    assert _spec is not None and _spec.loader is not None
    check_doc_links = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(check_doc_links)

ROOT = Path(__file__).resolve().parent.parent

EXPECTED_POST = 27
EXPECTED_PKG = 14
EXPECTED_PNG_S3 = 20
EXPECTED_PNG_P27 = 12
EXPECTED_ASSETS = 18
EXPECTED_SECTIONS = 20
EXPECTED_MIGR = 65
EXPECTED_CLI = 13
EXPECTED_TABS = 4
ALMANAC_SUMMARY_MAX_LINES = 50

ARCH = ROOT / "docs/ARCHITECTURE.md"
DOC_AGENTS = ROOT / "docs/AGENTS.md"
ROOT_AGENTS = ROOT / "AGENTS.md"
MINIAPP_AGENTS = ROOT / "miniapp/AGENTS.md"
ENGINE = ROOT / "docs/ENGINE_TEST_STATUS_2026-08.md"
ALMANAC = ROOT / "docs/SIMPLIFICATION_ALMANAC.md"

failures: list[str] = []


def fail(msg: str) -> None:
    failures.append(msg)


def rel(path: Path) -> str:
    return str(path.relative_to(ROOT))


def lines_of(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").splitlines()


def standing_docs() -> list[Path]:
    return [p for p in check_doc_links.SCAN if p.is_file()]


def p_post() -> None:
    srv = ROOT / "src/copytradeaster/miniapp/server.py"
    actual = srv.read_text(encoding="utf-8").count('add_post("/miniapp/api/')
    if actual != EXPECTED_POST:
        fail(f"{rel(srv)}:1: [P-POST] {actual} routes != pinned {EXPECTED_POST}")
        return
    pat = re.compile(
        r"(?<![A-Za-z0-9_])(\d+)\s+POST\s+`?/miniapp/api/\*"
        r"|(?<![A-Za-z0-9_])(\d+)\s+(?:miniapp\s+)?(?:api\s+)?routes?\b"
        r"|(?<![A-Za-z0-9_])(\d+)-methods?\b"
    )
    for path in standing_docs():
        text = path.read_text(encoding="utf-8")
        flat = text.replace("\n", " ")
        for mch in pat.finditer(flat):
            num = next(g for g in mch.groups() if g is not None)
            if int(num) != actual:
                lineno = text.count("\n", 0, mch.start()) + 1
                fail(f"{rel(path)}:{lineno}: [P-POST] claims {num} routes, code has {actual}")


def p_pkg() -> None:
    pkgs = sorted(
        p.name
        for p in (ROOT / "src/copytradeaster").iterdir()
        if p.is_dir() and p.name != "__pycache__"
    )
    if len(pkgs) != EXPECTED_PKG:
        fail(f"src/copytradeaster:1: [P-PKG] {len(pkgs)} packages != pinned {EXPECTED_PKG}")
        return
    atext = ARCH.read_text(encoding="utf-8")
    claim_line = next((n for n, line in enumerate(atext.splitlines(), 1) if "packages" in line), 1)
    for path in (ARCH, DOC_AGENTS, ROOT_AGENTS):
        for n, line in enumerate(lines_of(path), 1):
            mch = re.search(r"(\d+)\s+packages\b", line)
            if mch and int(mch.group(1)) != len(pkgs):
                fail(f"{rel(path)}:{n}: [P-PKG] claims {mch.group(1)} packages, fs has {len(pkgs)}")
    for pkg in pkgs:
        if pkg not in atext:
            fail(f"docs/ARCHITECTURE.md:{claim_line}: [P-PKG] package '{pkg}' not documented")


def p_link() -> None:
    for err in check_doc_links.check(True):
        fail(f"[P-LINK] {err}")


def p_coderef() -> None:
    pat = re.compile(r"\b(docs/[A-Za-z0-9_./-]+\.md)\b")
    for base in (ROOT / "src", ROOT / "tests"):
        for path in sorted(base.rglob("*.py")):
            for n, line in enumerate(lines_of(path), 1):
                for mch in pat.finditer(line):
                    target = ROOT / mch.group(1)
                    if not target.is_file():
                        fail(f"{rel(path)}:{n}: [P-CODEREF] missing target '{mch.group(1)}'")


def p_singlehome() -> None:
    for path in standing_docs():
        if path == ENGINE:
            continue
        for n, line in enumerate(lines_of(path), 1):
            if re.search(r"\b[0-9]+\s+passed\b", line):
                fail(f"{rel(path)}:{n}: [P-SINGLEHOME] suite counter outside {ENGINE.name}")


def p_symbol() -> None:
    forbidden = ("placeStrategyOrder", "updateStrategyOrder")
    for path in (*sorted((ROOT / "src").rglob("*.py")), *standing_docs()):
        for n, line in enumerate(lines_of(path), 1):
            for sym in forbidden:
                if sym in line:
                    fail(f"{rel(path)}:{n}: [P-SYMBOL] forbidden OTOCO symbol '{sym}'")


def p_docmap() -> None:
    map_text = DOC_AGENTS.read_text(encoding="utf-8")
    for path in sorted((ROOT / "docs").rglob("*.md")):
        if path == DOC_AGENTS:
            continue
        rel_docs = str(path.relative_to(ROOT / "docs"))
        if rel_docs not in map_text and path.name not in map_text:
            fail(f"docs/AGENTS.md:1: [P-DOCMAP] living doc not indexed: docs/{rel_docs}")


def p_png() -> None:
    map_text = DOC_AGENTS.read_text(encoding="utf-8")
    for rel_dir, expected in (
        ("docs/reports/acceptance-s3", EXPECTED_PNG_S3),
        ("docs/reports/acceptance-p27", EXPECTED_PNG_P27),
    ):
        actual = sum(1 for p in (ROOT / rel_dir).iterdir() if p.is_file())
        if actual != expected:
            fail(f"{rel_dir}:1: [P-PNG] {actual} files != pinned {expected}")
        if rel_dir not in map_text:
            fail(f"docs/AGENTS.md:1: [P-PNG] missing map row for {rel_dir}/")


def p_assets() -> None:
    rel_dir = "docs/reports/assets/stage3-mini-app"
    actual = sum(1 for p in (ROOT / rel_dir).rglob("*") if p.is_file())
    if actual != EXPECTED_ASSETS:
        fail(f"{rel_dir}:1: [P-ASSETS] {actual} files != pinned {EXPECTED_ASSETS}")
    if rel_dir not in DOC_AGENTS.read_text(encoding="utf-8"):
        fail(f"docs/AGENTS.md:1: [P-ASSETS] missing map row for {rel_dir}/")


def p_sections() -> None:
    secs = [line for line in lines_of(ARCH) if re.match(r"## [0-9]+\.", line)]
    if len(secs) != EXPECTED_SECTIONS:
        fail(
            f"docs/ARCHITECTURE.md:1: [P-SECTIONS] {len(secs)} numbered sections"
            f" != pinned {EXPECTED_SECTIONS}"
        )
        return
    for path in (ROOT_AGENTS, DOC_AGENTS):
        for n, line in enumerate(lines_of(path), 1):
            mch = re.search(r"§§1\s*[–-]\s*(\d+)", line)
            if mch and int(mch.group(1)) != len(secs):
                fail(
                    f"{rel(path)}:{n}: [P-SECTIONS] claims §§1-{mch.group(1)}, file has {len(secs)}"
                )


def p_migr() -> None:
    mig = ROOT / "src/copytradeaster/storage/migrations.py"
    tree = ast.parse(mig.read_text(encoding="utf-8"))
    actual = next(
        len(node.value.elts)
        for node in ast.walk(tree)
        if isinstance(node, (ast.Assign, ast.AnnAssign))
        and any(
            getattr(target, "id", "") == "MIGRATIONS"
            for target in ([node.target] if isinstance(node, ast.AnnAssign) else node.targets)
        )
    )
    if actual != EXPECTED_MIGR:
        fail(f"{rel(mig)}:1: [P-MIGR] {actual} migrations != pinned {EXPECTED_MIGR}")
        return
    for path in (ROOT_AGENTS, ARCH, ALMANAC):
        if not path.is_file():
            continue
        for n, line in enumerate(lines_of(path), 1):
            for mch in re.finditer(r"0\.\.(\d+)|(\d+)\s+migrations?\b", line):
                num = next(g for g in mch.groups() if g is not None)
                if int(num) != actual and not (mch.group(1) and int(num) == actual - 1):
                    fail(
                        f"{rel(path)}:{n}: [P-MIGR] claims {mch.group(0)}, code has"
                        f" {actual} (0..{actual - 1})"
                    )


def p_cli() -> None:
    main_cli = ROOT / "src/copytradeaster/cli/main.py"
    actual = len(
        re.findall(
            r"^    .{0,40}?(?<!user_)sub\.add_parser\(",
            main_cli.read_text(encoding="utf-8"),
            re.M,
        )
    )
    if actual != EXPECTED_CLI:
        fail(f"{rel(main_cli)}:1: [P-CLI] {actual} subcommands != pinned {EXPECTED_CLI}")
        return
    for n, line in enumerate(lines_of(ROOT_AGENTS), 1):
        mch = re.search(r"(\d+)\s+CLI\s+subcommands?|(\d+)\s+subcommands?", line)
        if mch:
            num = next(g for g in mch.groups() if g is not None)
            if int(num) != actual:
                fail(f"AGENTS.md:{n}: [P-CLI] claims {num} subcommands, code has {actual}")


def p_tabs() -> None:
    nav = ROOT / "miniapp/src/navigation.ts"
    actual = len(
        set(
            re.findall(
                r"['\"](home|positions|activity|settings)['\"]",
                nav.read_text(encoding="utf-8"),
            )
        )
    )
    if actual != EXPECTED_TABS:
        fail(f"{rel(nav)}:1: [P-TABS] {actual} root tabs != pinned {EXPECTED_TABS}")
        return
    for path in (ROOT_AGENTS, MINIAPP_AGENTS):
        for n, line in enumerate(lines_of(path), 1):
            mch = re.search(r"(\d+)-tab\b", line)
            if mch and int(mch.group(1)) != actual:
                fail(f"{rel(path)}:{n}: [P-TABS] claims {mch.group(1)}-tab, code has {actual}")


def p_almanac() -> None:
    if not ALMANAC.is_file():
        fail("docs/SIMPLIFICATION_ALMANAC.md:1: [P-ALMANAC] file missing")
        return
    alines = lines_of(ALMANAC)
    divider = next((i for i, line in enumerate(alines) if line.strip() == "---"), len(alines))
    if divider >= ALMANAC_SUMMARY_MAX_LINES:
        fail(
            f"docs/SIMPLIFICATION_ALMANAC.md:{divider + 1}: [P-ALMANAC] human summary"
            f" is {divider} lines (>= {ALMANAC_SUMMARY_MAX_LINES})"
        )
    for path in (ROOT_AGENTS, DOC_AGENTS):
        if ALMANAC.name not in path.read_text(encoding="utf-8"):
            fail(f"{rel(path)}:1: [P-ALMANAC] missing pointer to {ALMANAC.name}")


def p_lang() -> None:
    cyrillic = re.compile(r"[\u0400-\u04FF]")
    inline_code = re.compile(r"`[^`]*`")
    for path in standing_docs():
        in_fence = False
        for n, line in enumerate(lines_of(path), 1):
            if line.lstrip().startswith("```"):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            prose = inline_code.sub("", line)
            if cyrillic.search(prose):
                fail(
                    f"{rel(path)}:{n}: [P-LANG] non-English prose outside backticks"
                    " (keep docs in English; quote UI strings in backticks)"
                )


PROBES = (
    ("P-POST", p_post),
    ("P-PKG", p_pkg),
    ("P-LINK", p_link),
    ("P-CODEREF", p_coderef),
    ("P-SINGLEHOME", p_singlehome),
    ("P-SYMBOL", p_symbol),
    ("P-DOCMAP", p_docmap),
    ("P-PNG", p_png),
    ("P-ASSETS", p_assets),
    ("P-SECTIONS", p_sections),
    ("P-MIGR", p_migr),
    ("P-CLI", p_cli),
    ("P-TABS", p_tabs),
    ("P-ALMANAC", p_almanac),
    ("P-LANG", p_lang),
)


def main() -> int:
    passed = 0
    for name, fn in PROBES:
        before = len(failures)
        fn()
        if len(failures) == before:
            passed += 1
            print(f"PASS {name}")
    print(
        "SKIPPED suite-counters: hot suite-run facts need pytest/vitest executions;"
        f" home is {ENGINE.name}."
    )
    for line in failures:
        print(f"FAIL {line}")
    print(f"check_doc_facts: {passed} passed, 1 skipped, {len(failures)} failed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
