"""list_macho in build_app_tauri.sh must run on macOS's stock bash 3.2 and list every Mach-O file (#1641)."""

import re
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "package" / "build_app_tauri.sh"


def _list_macho_source() -> str:
    text = SCRIPT.read_text()
    m = re.search(r"^ *list_macho\(\) \{\n.*?^ *\}\n", text, re.S | re.M)
    assert m, "list_macho() not found in build_app_tauri.sh"
    return m.group(0)


def test_case_pattern_inside_command_substitution_is_parenthesised():
    # bash 3.2 ends "$( ... )" at the first unbalanced ")" and does not parse `case`, so a bare
    # `*Mach-O*)` is a syntax error on macOS (CI run 50496803430). Linux bash accepts both forms,
    # so this cannot be caught by running the function here.
    src = _list_macho_source()
    assert re.search(r"\bin \(\*Mach-O\*\)", src), src
    assert not re.search(r"\bin \*Mach-O\*\)", src), src


def test_lists_macho_paths_including_quotes_and_spaces(tmp_path):
    root = tmp_path / "app"
    root.mkdir()
    for name in ["bin ary", "it's", "plain.txt", "lib.dylib"]:
        (root / name).write_text(name)
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    # Stub `file -b -- PATH`: universal binaries print one line per architecture.
    (fake_bin / "file").write_text(
        '#!/bin/bash\ncase "$3" in\n'
        '  *plain.txt) echo "ASCII text";;\n'
        '  *lib.dylib) printf "Mach-O universal binary with 2 architectures\\n%s (for architecture x86_64):\\tMach-O 64-bit\\n" "$3";;\n'
        '  *) echo "Mach-O 64-bit executable arm64";;\nesac\n'
    )
    (fake_bin / "file").chmod(0o755)
    script = _list_macho_source() + f'\nlist_macho "{root}"\n'
    r = subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        env={"PATH": f"{fake_bin}:/usr/bin:/bin"},
    )
    assert r.returncode == 0, r.stderr
    assert sorted(r.stdout.splitlines()) == sorted(str(root / n) for n in ["bin ary", "it's", "lib.dylib"])


def test_list_macho_fails_when_find_fails(tmp_path):
    script = _list_macho_source() + f'\nlist_macho "{tmp_path}/missing"\n'
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert r.returncode == 1
    assert "Could not list Mach-O files" in r.stderr
