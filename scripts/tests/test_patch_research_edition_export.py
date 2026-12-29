import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "patch_research_edition_export.py"
SPEC = importlib.util.spec_from_file_location("patch_research_edition_export", SCRIPT)
assert SPEC and SPEC.loader
patcher = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(patcher)

CONFIG_PATCHER_PATH = Path(__file__).parents[1] / "patch_research_edition_config.py"
CONFIG_SPEC = importlib.util.spec_from_file_location(
    "patch_research_edition_config", CONFIG_PATCHER_PATH
)
assert CONFIG_SPEC and CONFIG_SPEC.loader
config_patcher = importlib.util.module_from_spec(CONFIG_SPEC)
CONFIG_SPEC.loader.exec_module(config_patcher)


API_TEST_SRC = "fn csv_test() {\n" + patcher.CSV_TEST_NEEDLE + "    }\n"
CLIENT_TEST_SRC = "fn test_full() {\n" + patcher.CLIENT_TEST_NEEDLE + "    }\n"


def _write_tree(
    tmp_path: Path,
    util: str,
    mod: str,
    api_test: str = None,
    client_test: str = None,
) -> Path:
    server_rust = tmp_path / "aw-server-rust"
    endpoints = server_rust / "aw-server" / "src" / "endpoints"
    endpoints.mkdir(parents=True)
    (endpoints / "util.rs").write_text(util, encoding="utf-8")
    (endpoints / "mod.rs").write_text(mod, encoding="utf-8")
    (server_rust / "aw-server" / "tests").mkdir()
    (server_rust / "aw-server" / "tests" / "api.rs").write_text(
        API_TEST_SRC if api_test is None else api_test, encoding="utf-8"
    )
    (server_rust / "aw-client-rust" / "tests").mkdir(parents=True)
    (server_rust / "aw-client-rust" / "tests" / "test.rs").write_text(
        CLIENT_TEST_SRC if client_test is None else client_test, encoding="utf-8"
    )
    return tmp_path


# util.rs as of aw-server-rust#721/#722: the export struct, the streaming
# BucketsExportRocket, and the CSV export. Built from the patcher's own anchors
# so the fixture tracks them; test_live_tree_* checks them against the real tree.
UTIL_SRC = (
    "use std::fs::File;\n\n"
    + patcher.STRUCT_NEEDLE
    + "\nfn export_filename() {}\n\n"
    + patcher.EXPORT_INSERT_NEEDLE
    + "\n// ── CSV streaming export\n\n"
    + patcher.CSV_NEEDLE
    + "        datastore.get_bucket(bucket_id)?;\n    }\n}\n"
)

MOD_SRC = """mod util;
mod export;
mod hostcheck;
"""

ENDPOINTS = "aw-server-rust/aw-server/src/endpoints"


def _util(root: Path) -> str:
    return (root / ENDPOINTS / "util.rs").read_text(encoding="utf-8")


def _mod(root: Path) -> str:
    return (root / ENDPOINTS / "mod.rs").read_text(encoding="utf-8")


def _fn_body(text: str, signature: str) -> str:
    start = text.index(signature)
    end = text.index("\n}\n", start)
    return text[start:end]


def test_patch_inserts_module_and_all_anchors(tmp_path: Path):
    root = _write_tree(tmp_path, UTIL_SRC, MOD_SRC)

    patcher.patch_tree(root)

    util = _util(root)
    assert (root / ENDPOINTS / "export_sanitize.rs").is_file()
    assert "mod export_sanitize;" in _mod(root)
    for marker in (patcher.MARKER, patcher.STRUCT_MARKER, patcher.CSV_MARKER):
        assert util.count(marker) == 1, marker
    # None of the original streaming export code paths survive
    assert patcher.EXPORT_INSERT_NEEDLE not in util
    assert "spawn_export_stream(self.datastore" not in util


def test_json_export_is_sanitized_before_headers_with_409(tmp_path: Path):
    root = _write_tree(tmp_path, UTIL_SRC, MOD_SRC)
    patcher.patch_tree(root)
    util = _util(root)

    helper = _fn_body(util, "fn research_sanitized_export(")
    # The sanitizer's refusal is a 409, other failures are errors too.
    assert "sanitize_buckets_export(export)" in helper
    assert "Status::Conflict" in helper
    assert "Status::InternalServerError" in helper
    # Unnamed tempfiles only (removed when dropped, on every path)
    assert helper.count("tempfile::tempfile()") == 2
    assert "NamedTempFile" not in util

    # `new` runs it (before any response exists) and `?` returns its error
    new = _fn_body(util, "impl BucketsExportRocket {")
    assert "research_sanitized_export(datastore, bucket_id)?" in new
    assert new.index("research_sanitized_export") < new.index("Ok(Self {")

    # The download name comes from the sanitized export, not from
    # `export_filename`, whose bucket id contains the hostname
    assert "let (sanitized, filename) = research_sanitized_export(" in new
    assert "filename = export_filename(" not in util
    assert "export.buckets.keys()" in helper

    # The responder only streams the sanitized spool
    responder = _fn_body(util, "impl<'r> Responder<'r, 'static> for BucketsExportRocket")
    assert "from_std(self.sanitized)" in responder
    assert "export_to_file" not in responder
    assert "spawn_export_stream" not in responder


def test_date_range_reaches_the_sanitized_export(tmp_path: Path):
    # aw-server-rust#857: the JSON exports take start and end. If the patch
    # dropped them, "export these three days" would export everything.
    util_src = UTIL_SRC
    for (_, old, _, _), (_, new, _, _) in zip(
        patcher.UTIL_EDITS, patcher.UTIL_EDITS_WITH_DATES
    ):
        util_src = util_src.replace(old, new)
    assert util_src.count("start: Option<DateTime<Utc>>") == 3  # struct, new, CSV
    root = _write_tree(tmp_path, util_src, MOD_SRC)

    patcher.patch_tree(root)

    util = _util(root)
    for marker in (patcher.MARKER, patcher.STRUCT_MARKER, patcher.CSV_MARKER):
        assert util.count(marker) == 1, marker
    helper = _fn_body(util, "fn research_sanitized_export(")
    assert "datastore.export_to_file(bucket_id, start, end, staging)?" in helper
    new = _fn_body(util, "impl BucketsExportRocket {")
    assert "research_sanitized_export(datastore, bucket_id, start, end)?" in new
    assert "spawn_export_stream(self.datastore" not in util

    patcher.patch_tree(root)  # idempotent
    assert _util(root) == util


def test_patch_fails_closed_when_only_half_the_export_takes_dates(tmp_path: Path):
    dated = patcher.UTIL_EDITS_WITH_DATES
    for i in (0, 1):
        util = UTIL_SRC.replace(patcher.UTIL_EDITS[i][1], dated[i][1])
        root = _write_tree(tmp_path / str(i), util, MOD_SRC)
        with pytest.raises(ValueError, match="insertion point, found 0"):
            patcher.patch_tree(root)
        assert _util(root) == util


def _export_body_tree(tmp_path: Path, **kwargs) -> Path:
    """A server with aw-server-rust#1015."""
    struct, export, _ = patcher.UTIL_EDITS_WITH_BODY
    util = (
        UTIL_SRC.replace(patcher.STRUCT_NEEDLE, struct[1])
        .replace(patcher.EXPORT_INSERT_NEEDLE, export[1])
        .replace("fn export_filename() {}", patcher.EXPORT_BODY + "}")
    )
    kwargs.setdefault("api_test", API_TEST_SRC + patcher.DAMAGED_TEST_NEEDLE)
    return _write_tree(tmp_path, util, MOD_SRC, **kwargs)


def test_export_body_server_gets_the_sanitized_export(tmp_path: Path):
    root = _export_body_tree(tmp_path)
    assert "ExportBody::spawn(" in _util(root)

    patcher.patch_tree(root)

    util = _util(root)
    for marker in (patcher.MARKER, patcher.STRUCT_MARKER, patcher.CSV_MARKER):
        assert util.count(marker) == 1, marker
    assert "research_sanitized_export(datastore, bucket_id, start, end)?" in util
    assert "from_std(self.sanitized)" in util
    assert "ExportBody::spawn(" not in util  # nothing streams the raw export
    assert "SeekFrom" not in util  # that server doesn't import it
    api = (root / "aw-server-rust/aw-server/tests/api.rs").read_text(encoding="utf-8")
    assert api.count(patcher.DAMAGED_TEST_MARKER) == 1
    assert patcher.DAMAGED_TEST_NEEDLE not in api

    patcher.patch_tree(root)  # idempotent
    assert _util(root) == util


def test_export_body_server_fails_closed(tmp_path: Path):
    # Its test for a damaged database asserts the standard behaviour
    root = _export_body_tree(tmp_path / "a", api_test=API_TEST_SRC)
    before = _util(root)
    with pytest.raises(ValueError, match="damaged-export test insertion point, found 0"):
        patcher.patch_tree(root)
    assert _util(root) == before

    root = _export_body_tree(tmp_path / "b")
    util = root / ENDPOINTS / "util.rs"
    changed = _util(root).replace("ExportBody::spawn(", "ExportBody::other(")
    util.write_text(changed, encoding="utf-8")
    with pytest.raises(ValueError, match="export-sanitizer insertion point, found 0"):
        patcher.patch_tree(root)
    assert _util(root) == changed


def test_csv_export_returns_403(tmp_path: Path):
    root = _write_tree(tmp_path, UTIL_SRC, MOD_SRC)
    patcher.patch_tree(root)
    new = _fn_body(_util(root), "impl BucketEventsCsvRocket {")
    body = new.split(") -> Result<Self, HttpErrorJson> {", 1)[1]
    # The very first statement refuses; nothing touches the datastore before it
    first = body.strip().splitlines()
    assert first[0].startswith("// " + patcher.CSV_MARKER)
    assert first[1].strip() == "return Err(HttpErrorJson::new("
    assert "Status::Forbidden" in body.split("));", 1)[0]
    assert "CSV export is disabled in Research Edition" in body


def test_patch_is_idempotent(tmp_path: Path):
    root = _write_tree(tmp_path, UTIL_SRC, MOD_SRC)
    patcher.patch_tree(root)
    first = _util(root)
    patcher.patch_tree(root)
    assert _util(root) == first
    assert _mod(root).count("mod export_sanitize;") == 1


@pytest.mark.parametrize(
    "anchor,name",
    [
        ("STRUCT_NEEDLE", "export-struct"),
        ("EXPORT_INSERT_NEEDLE", "export-sanitizer"),
        ("CSV_NEEDLE", "csv-export"),
    ],
)
def test_patch_fails_closed_without_any_one_anchor(tmp_path: Path, anchor, name):
    util = UTIL_SRC.replace(getattr(patcher, anchor), "// changed upstream\n")
    root = _write_tree(tmp_path, util, MOD_SRC)
    with pytest.raises(ValueError, match=f"exactly one {name} insertion point, found 0"):
        patcher.patch_tree(root)
    # Nothing was written: no half-patched tree
    assert _util(root) == util
    assert _mod(root) == MOD_SRC
    assert not (root / ENDPOINTS / "export_sanitize.rs").exists()


def test_patch_fails_closed_on_duplicate_anchor(tmp_path: Path):
    util = UTIL_SRC + patcher.CSV_NEEDLE
    root = _write_tree(tmp_path, util, MOD_SRC)
    with pytest.raises(ValueError, match="csv-export insertion point, found 2"):
        patcher.patch_tree(root)


def test_patch_fails_closed_without_mod_anchor(tmp_path: Path):
    root = _write_tree(tmp_path, UTIL_SRC, "mod util;\n")
    with pytest.raises(ValueError, match="export-sanitize module insertion point"):
        patcher.patch_tree(root)
    assert _util(root) == UTIL_SRC


def test_patch_fails_closed_on_pre_721_endpoints(tmp_path: Path):
    # The #1449 shape (sanitizer spliced after export_to_file in `new`) is gone
    # upstream; a tree still shaped like that must not be half patched.
    legacy_util = (
        "impl BucketsExportRocket {\n    pub fn new() {\n"
        "        let (mut file, name) = datastore.export_to_file(bucket_id, file)?;\n"
        "    }\n}\n"
    )
    root = _write_tree(tmp_path, legacy_util, MOD_SRC)
    with pytest.raises(ValueError, match="found 0"):
        patcher.patch_tree(root)


def test_upstream_tests_are_rewritten_for_research(tmp_path: Path):
    root = _write_tree(tmp_path, UTIL_SRC, MOD_SRC)
    patcher.patch_tree(root)
    api = (root / "aw-server-rust/aw-server/tests/api.rs").read_text(encoding="utf-8")
    client = (root / "aw-server-rust/aw-client-rust/tests/test.rs").read_text(
        encoding="utf-8"
    )
    assert patcher.CSV_TEST_MARKER in api
    assert "Status::Forbidden" in api and "Status::Ok" not in api
    assert patcher.CLIENT_TEST_MARKER in client
    assert "assert!(!all.buckets.contains_key(&bucketname));" in client
    assert "research-participant" in client
    assert "import_bucket" not in client


@pytest.mark.parametrize("which", ["api_test", "client_test"])
def test_patch_fails_closed_without_test_anchor(tmp_path: Path, which):
    root = _write_tree(tmp_path, UTIL_SRC, MOD_SRC, **{which: "fn changed() {}\n"})
    with pytest.raises(ValueError, match="test insertion point, found 0"):
        patcher.patch_tree(root)
    # Nothing was written, not even the server edits
    assert _util(root) == UTIL_SRC


GIT_DEP = '{crate} = {{ git = "https://github.com/ActivityWatch/aw-server-rust.git", branch = "master" }}\n'
TAURI_MANIFEST = '[dependencies]\nserde = "1"\n' + "".join(
    GIT_DEP.format(crate=crate) for crate in patcher.TAURI_SERVER_CRATES
)


def _write_tauri_manifest(root: Path, text: str = TAURI_MANIFEST) -> Path:
    manifest = root / patcher.TAURI_CARGO_TOML
    manifest.parent.mkdir(parents=True)
    manifest.write_text(text, encoding="utf-8")
    return manifest


def test_tauri_builds_the_patched_submodule(tmp_path: Path):
    root = _write_tree(tmp_path, UTIL_SRC, MOD_SRC)
    manifest = _write_tauri_manifest(root)

    patcher.main(["--tauri", str(root)])
    text = manifest.read_text(encoding="utf-8")

    assert "git =" not in text
    for crate in patcher.TAURI_SERVER_CRATES:
        assert f'{crate} = {{ path = "../../aw-server-rust/{crate}" }}\n' in text
    # The relative path resolves to the tree that was just patched
    server = (manifest.parent / "../../aw-server-rust/aw-server").resolve()
    assert (server / "src/endpoints/export_sanitize.rs").is_file()

    patcher.main(["--tauri", str(root)])  # idempotent
    assert manifest.read_text(encoding="utf-8") == text


def test_qt_leaves_the_tauri_manifest_alone(tmp_path: Path):
    root = _write_tree(tmp_path, UTIL_SRC, MOD_SRC)
    manifest = _write_tauri_manifest(root)
    patcher.main([str(root)])
    assert manifest.read_text(encoding="utf-8") == TAURI_MANIFEST


@pytest.mark.parametrize(
    "manifest,message",
    [
        # A dependency moved to another form, so it would stay unpatched
        (
            TAURI_MANIFEST.replace('branch = "master"', 'rev = "abc"', 1),
            "exactly one aw-server Git dependency, found 0",
        ),
        # aw-tauri started using another aw-server-rust crate
        (TAURI_MANIFEST + GIT_DEP.format(crate="aw-query"), "still depends on"),
    ],
)
def test_tauri_manifest_drift_fails_closed(tmp_path: Path, manifest, message):
    root = _write_tree(tmp_path, UTIL_SRC, MOD_SRC)
    path = _write_tauri_manifest(root, manifest)
    with pytest.raises(ValueError, match=message):
        patcher.patch_tree(root, tauri=True)
    assert path.read_text(encoding="utf-8") == manifest
    assert _util(root) == UTIL_SRC


def test_live_tauri_manifest_is_patchable():
    manifest = Path(__file__).resolve().parents[2] / patcher.TAURI_CARGO_TOML
    if not manifest.is_file():
        pytest.skip("aw-tauri not checked out")
    patcher._tauri_manifest_text(manifest)


def test_live_tree_is_patchable_or_already_patched():
    root = Path(__file__).resolve().parents[2]
    util = root / ENDPOINTS / "util.rs"
    if not util.is_file():
        pytest.skip("aw-server-rust not checked out")
    util_text = util.read_text(encoding="utf-8")
    checks = [(util, patcher.util_edits(util_text))] + [
        (root / "aw-server-rust" / relative, edits)
        for relative, edits in patcher.test_edits(util_text)
    ]
    for path, edits in checks:
        text = path.read_text(encoding="utf-8")
        for name, needle, _, marker in edits:
            assert marker in text or text.count(needle) == 1, (
                f"aw-server-rust no longer matches the research export patch ({name}); "
                "update scripts/patch_research_edition_export.py"
            )


def test_sanitizer_allowlist_covers_config_categories():
    rust = (
        Path(__file__).parents[1] / "research_edition" / "export_sanitize.rs"
    ).read_text(encoding="utf-8")
    expected = {c for _, c in config_patcher.CATEGORY_MAP} | set(
        config_patcher.APP_CATEGORY_MAP.values()
    )
    expected.update({"Excluded", "excluded"})
    missing = [category for category in expected if f'"{category}"' not in rust]
    assert missing == []


def test_every_research_build_patches_the_export_sanitizer():
    workflow = (
        Path(__file__).resolve().parents[2] / ".github" / "workflows" / "release.yml"
    ).read_text(encoding="utf-8")

    assert workflow.count("python3 scripts/patch_research_edition_config.py") == 3
    assert workflow.count("python3 scripts/patch_research_edition_export.py") == 3
    tauri_job = workflow[workflow.index("name: Build Tauri artifacts (") :]
    assert tauri_job.count("python3 scripts/patch_research_edition_export.py --tauri\n") == 1
