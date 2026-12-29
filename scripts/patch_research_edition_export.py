#!/usr/bin/env python3
"""Patch aw-server-rust's export endpoints for the Research Edition build.

Run as part of the CI build for research edition:

    python3 scripts/patch_research_edition_export.py [repo-root]           # Qt
    python3 scripts/patch_research_edition_export.py --tauri [repo-root]   # Tauri

Standard builds never run this script, so the export endpoints stay unchanged
outside Research Edition. The patch is fail-closed: every anchor below must
match exactly once (or already be patched), otherwise the build aborts rather
than shipping an unsanitized artifact.

What it does (ActivityWatch/activitywatch#1449 anchored the sanitizer the last
time; this follows aw-server-rust#721 and #722):

A. JSON export (``/api/0/export``, ``/api/0/buckets/<id>/export``). Since
   aw-server-rust#721 the export is serialized on a background thread after the
   200 headers are sent, so a sanitizer failure there could no longer turn
   into an error response. In research builds ``BucketsExportRocket::new``
   instead spools the export, sanitizes it and spools the result again, all
   before any headers, so a failure is still a fail-closed 409 (500 for I/O
   errors), and ``respond_to`` only streams the sanitized tempfile, under a file
   name without the hostname. The
   sanitizer needs the whole export (fail closed on unfiltered events, identity
   collisions across buckets); research exports are category-only, so this
   gives up stream-after-headers only where the data is already small.
B. CSV export (``/api/0/buckets/<id>/export/csv``, aw-server-rust#722) streams
   raw events and has no sanitizer, so research builds disable it:
   ``BucketEventsCsvRocket::new`` returns 403.

The research legs run the full aw-server-rust test suite, so the upstream tests
that assert the standard behaviour (the CSV export and the export of a damaged
database in aw-server, and the export round trip in aw-client-rust) are rewritten
to assert the research behaviour: CSV export is 403, a damaged database is a 500,
and exports contain no real hostname or bucket id.

C. ``--tauri``: aw-tauri compiles aw-server-rust from the Git revision in its own
   Cargo.lock, so patching the submodule alone never reached the Tauri bundle.
   With this flag, aw-tauri's aw-server-rust dependencies become path
   dependencies on the patched submodule. ``check_tauri_server.py`` has already
   verified that both are the same revision, so only the sanitizer differs.

Tempfiles come from ``tempfile::tempfile()``, which are unnamed (unlinked on
Unix, delete-on-close on Windows), so they are removed on every path, including
errors, as soon as the handle is dropped.
"""
from __future__ import annotations

import argparse
import pathlib
import re
import shutil
import sys
from typing import List, Optional, Sequence, Tuple

# One marker per anchor, so a partially patched tree is detected.
MARKER = "RESEARCH_EDITION_EXPORT_SANITIZE"
STRUCT_MARKER = "RESEARCH_EDITION_EXPORT_STRUCT"
CSV_MARKER = "RESEARCH_EDITION_CSV_EXPORT_DISABLED"

# A: the export struct gains the sanitized spool.
STRUCT_NEEDLE = """pub struct BucketsExportRocket {
    datastore: aw_datastore::Datastore,
    bucket_id: Option<String>,
    filename: String,
}
"""

STRUCT_REPLACEMENT = f"""// {STRUCT_MARKER}: research builds serve a sanitized spool built before
// headers; the streaming fields are kept but unused.
#[allow(dead_code)]
pub struct BucketsExportRocket {{
    datastore: aw_datastore::Datastore,
    bucket_id: Option<String>,
    filename: String,
    sanitized: File,
}}

/// Export, sanitize and re-spool, before any headers are sent, so a failure is
/// an error response (409 when the sanitizer refuses) instead of a 200 with a
/// truncated body. Both tempfiles are unnamed and removed when dropped.
/// Also returns the download name, which uses the sanitized bucket id because the
/// real one contains the hostname.
fn research_sanitized_export(
    datastore: &aw_datastore::Datastore,
    bucket_id: Option<&str>,
) -> Result<(File, String), HttpErrorJson> {{
    let io_error = |err: std::io::Error| {{
        error!("Failed to prepare sanitized export: {{err}}");
        HttpErrorJson::new(
            Status::InternalServerError,
            "Failed to prepare export file".into(),
        )
    }};
    let staging = tempfile::tempfile().map_err(io_error)?;
    let (mut staging, _) = datastore.export_to_file(bucket_id, staging)?;
    staging.rewind().map_err(io_error)?;
    let export: aw_models::BucketsExport =
        serde_json::from_reader(std::io::BufReader::new(&staging)).map_err(|err| {{
            error!("Failed to parse export for sanitizing: {{err}}");
            HttpErrorJson::new(
                Status::InternalServerError,
                "Failed to prepare export file".into(),
            )
        }})?;
    drop(staging);
    let export = super::export_sanitize::sanitize_buckets_export(export)
        .map_err(|err| HttpErrorJson::new(Status::Conflict, err))?;
    let filename = match export.buckets.keys().next() {{
        Some(id) if export.buckets.len() == 1 => {{
            content_disposition(&format!("aw-bucket-export_{{id}}.json"))
        }}
        _ => content_disposition("aw-buckets-export.json"),
    }};
    let mut sanitized = tempfile::tempfile().map_err(io_error)?;
    {{
        let mut writer = std::io::BufWriter::new(&mut sanitized);
        serde_json::to_writer(&mut writer, &export).map_err(|err| {{
            error!("Failed to write sanitized export: {{err}}");
            HttpErrorJson::new(
                Status::InternalServerError,
                "Failed to prepare export file".into(),
            )
        }})?;
        std::io::Write::flush(&mut writer).map_err(io_error)?;
    }}
    sanitized.rewind().map_err(io_error)?;
    Ok((sanitized, filename))
}}
"""

# A: BucketsExportRocket::new and its Responder, as of aw-server-rust#721.
EXPORT_INSERT_NEEDLE = """impl BucketsExportRocket {
    pub fn new(
        datastore: &aw_datastore::Datastore,
        bucket_id: Option<&str>,
    ) -> Result<Self, HttpErrorJson> {
        // Resolve the download name and 404 missing buckets before the
        // response is built. Serialization itself runs after headers so a
        // slow export does not look like a hung connection.
        let filename = export_filename(datastore, bucket_id)?;
        Ok(Self {
            datastore: datastore.clone(),
            bucket_id: bucket_id.map(str::to_owned),
            filename,
        })
    }
}

impl<'r> Responder<'r, 'static> for BucketsExportRocket {
    fn respond_to(self, _: &Request) -> response::Result<'static> {
        let (reader, writer) = pipe().map_err(|err| {
            error!("Failed to open export pipe: {err}");
            Status::InternalServerError
        })?;
        spawn_export_stream(self.datastore, self.bucket_id, writer);
        Response::build()
            .status(Status::Ok)
            .header(Header::new("Content-Disposition", self.filename))
            .header(ContentType::JSON)
            .streamed_body(rocket::tokio::fs::File::from_std(pipe_reader_to_file(
                reader,
            )))
            .ok()
    }
}
"""

EXPORT_INSERT_REPLACEMENT = f"""impl BucketsExportRocket {{
    pub fn new(
        datastore: &aw_datastore::Datastore,
        bucket_id: Option<&str>,
    ) -> Result<Self, HttpErrorJson> {{
        // Still the 404 for a missing bucket; its name contains the hostname.
        export_filename(datastore, bucket_id)?;
        // {MARKER}: sanitize before headers so failures stay fail-closed.
        let (sanitized, filename) = research_sanitized_export(datastore, bucket_id)?;
        Ok(Self {{
            datastore: datastore.clone(),
            bucket_id: bucket_id.map(str::to_owned),
            filename,
            sanitized,
        }})
    }}
}}

impl<'r> Responder<'r, 'static> for BucketsExportRocket {{
    fn respond_to(self, _: &Request) -> response::Result<'static> {{
        // Research Edition: only the sanitized spool built in `new` is sent.
        Response::build()
            .status(Status::Ok)
            .header(Header::new("Content-Disposition", self.filename))
            .header(ContentType::JSON)
            .streamed_body(rocket::tokio::fs::File::from_std(self.sanitized))
            .ok()
    }}
}}
"""

# B: the CSV export (aw-server-rust#722) streams raw events; disable it.
CSV_NEEDLE = """impl BucketEventsCsvRocket {
    pub fn new(
        datastore: &aw_datastore::Datastore,
        bucket_id: &str,
        start: Option<DateTime<Utc>>,
        end: Option<DateTime<Utc>>,
        limit: Option<u64>,
    ) -> Result<Self, HttpErrorJson> {
"""

CSV_REPLACEMENT = f"""impl BucketEventsCsvRocket {{
    #[allow(unreachable_code, unused_variables)]
    pub fn new(
        datastore: &aw_datastore::Datastore,
        bucket_id: &str,
        start: Option<DateTime<Utc>>,
        end: Option<DateTime<Utc>>,
        limit: Option<u64>,
    ) -> Result<Self, HttpErrorJson> {{
        // {CSV_MARKER}: raw-event CSV export has no sanitizer.
        return Err(HttpErrorJson::new(
            Status::Forbidden,
            "CSV export is disabled in Research Edition".into(),
        ));
"""

MOD_NEEDLE = "mod export;\n"
MOD_REPLACEMENT = "mod export;\nmod export_sanitize;\n"

# (name, needle, replacement, marker)
UTIL_EDITS: List[Tuple[str, str, str, str]] = [
    ("export-struct", STRUCT_NEEDLE, STRUCT_REPLACEMENT, STRUCT_MARKER),
    ("export-sanitizer", EXPORT_INSERT_NEEDLE, EXPORT_INSERT_REPLACEMENT, MARKER),
    ("csv-export", CSV_NEEDLE, CSV_REPLACEMENT, CSV_MARKER),
]


def _with_dates(code: str) -> str:
    """The same JSON export code, but with aw-server-rust#857's start and end."""
    code = re.sub(
        r"( +)(bucket_id: Option<(?:String|&str)>,\n)",
        r"\1\2\1start: Option<DateTime<Utc>>,\n\1end: Option<DateTime<Utc>>,\n",
        code,
    )
    for old, new in (
        (
            "bucket_id.map(str::to_owned),\n",
            "bucket_id.map(str::to_owned),\n            start,\n            end,\n",
        ),
        ("self.bucket_id, writer)", "self.bucket_id, self.start, self.end, writer)"),
        ("(bucket_id, staging)", "(bucket_id, start, end, staging)"),
        ("_export(datastore, bucket_id)", "_export(datastore, bucket_id, start, end)"),
    ):
        code = code.replace(old, new)
    return code


# The same edits for a server with aw-server-rust#857 (JSON export of a date range).
UTIL_EDITS_WITH_DATES: List[Tuple[str, str, str, str]] = [
    (name, _with_dates(needle), _with_dates(replacement), marker)
    for name, needle, replacement, marker in UTIL_EDITS[:2]
] + UTIL_EDITS[2:]


# aw-server-rust#1015: the body of an export is an ``ExportBody``, which breaks the
# connection off when the export fails. Only the Responder changed; research builds
# replace it with the same one as before.
EXPORT_BODY = "struct ExportBody {"
RESPONDER = "impl<'r> Responder<'r, 'static> for BucketsExportRocket {\n"
EXPORT_BODY_RESPONDER = RESPONDER + """    fn respond_to(self, _: &Request) -> response::Result<'static> {
        let Self {
            datastore,
            bucket_id,
            start,
            end,
            filename,
        } = self;
        let body = ExportBody::spawn(move || {
            let staging = tempfile::tempfile()
                .map_err(|err| format!("could not create the staging file: {err}"))?;
            datastore
                .export_to_file(bucket_id.as_deref(), start, end, staging)
                .map(|(file, _)| file)
                .map_err(|err| format!("{err:?}"))
        })
        .map_err(|err| {
            error!("Failed to open export pipe: {err}");
            Status::InternalServerError
        })?;
        Response::build()
            .status(Status::Ok)
            .header(Header::new("Content-Disposition", filename))
            .header(ContentType::JSON)
            .streamed_body(body)
            .ok()
    }
}
"""

UTIL_EDITS_WITH_BODY: List[Tuple[str, str, str, str]] = [
    (
        name,
        needle.split(RESPONDER)[0] + EXPORT_BODY_RESPONDER if marker == MARKER else needle,
        replacement,
        marker,
    )
    for name, needle, replacement, marker in UTIL_EDITS_WITH_DATES
]


def util_edits(util: str) -> List[Tuple[str, str, str, str]]:
    """The edits for this util.rs, whichever of the three versions it is."""
    if EXPORT_BODY in util:
        return UTIL_EDITS_WITH_BODY
    dated = UTIL_EDITS_WITH_DATES[0][1] in util
    return UTIL_EDITS_WITH_DATES if dated else UTIL_EDITS


# Upstream tests that assert the standard export behaviour, rewritten for
# research builds to assert the research behaviour instead (the research legs
# run the full aw-server-rust test suite against the patched server).
CSV_TEST_MARKER = "RESEARCH_EDITION_CSV_EXPORT_TEST"
CSV_TEST_NEEDLE = r"""        let client = Client::untracked(server).unwrap();
        let response = client
            .get("/api/0/buckets/testbucket/export/csv")
            .header(Header::new("Host", "127.0.0.1:5600"))
            .dispatch();
        assert_eq!(response.status(), Status::Ok);
        assert_eq!(
            response.content_type(),
            Some(ContentType::new("text", "csv"))
        );
        assert_eq!(
            response.headers().get_one("Content-Disposition"),
            Some("attachment; filename=\"aw-events-export-testbucket.csv\"")
        );
        let body = response.into_string().unwrap();
        // Header row
        assert!(body.starts_with("id,timestamp,duration,"), "header: {body}");
        // Quoted field for title with embedded double-quote
        assert!(
            body.contains("\"A \"\"quoted\"\" title\""),
            "quoting: {body}"
        );
        // Sub-millisecond duration is not truncated to 0.001000000
        assert!(body.contains("0.001500000"), "duration: {body}");
        // Spreadsheet formula prefixes are neutralized
        assert!(body.contains("'=cmd|calc"), "formula: {body}");
        // Event id present
        let event_id = inserted[0].id.unwrap().to_string();
        assert!(body.contains(&event_id), "id in body: {body}");

        // Missing bucket → 404 with JSON body
        let response = client
            .get("/api/0/buckets/nosuchbucket/export/csv")
            .header(Header::new("Host", "127.0.0.1:5600"))
            .dispatch();
        assert_eq!(response.status(), Status::NotFound);
        let body: Value = serde_json::from_str(&response.into_string().unwrap()).unwrap();
        assert!(body["message"].as_str().unwrap().contains("does not exist"));
"""

CSV_TEST_REPLACEMENT = f"""        let _ = inserted;
        // {CSV_TEST_MARKER}: CSV export is disabled in research builds, for
        // existing and missing buckets alike.
        let client = Client::untracked(server).unwrap();
        for bucket in ["testbucket", "nosuchbucket"] {{
            let response = client
                .get(format!("/api/0/buckets/{{bucket}}/export/csv"))
                .header(Header::new("Host", "127.0.0.1:5600"))
                .dispatch();
            assert_eq!(response.status(), Status::Forbidden);
            let body: Value = serde_json::from_str(&response.into_string().unwrap()).unwrap();
            assert_eq!(body["message"], "CSV export is disabled in Research Edition");
        }}
"""

# aw-server-rust#1015's test, so only in a server with ``ExportBody``.
DAMAGED_TEST_MARKER = "RESEARCH_EDITION_DAMAGED_EXPORT_TEST"
DAMAGED_TEST_NEEDLE = r"""        for path in [
            "export",
            "buckets/damaged/export",
            "buckets/damaged/export/csv",
        ] {
            let response = get(path).unwrap();
            assert_eq!(response.status().as_u16(), 200, "{path}");
            let body = response.bytes();
            // A timeout is an error too, but then the client was left waiting.
            assert!(
                matches!(&body, Err(err) if !err.is_timeout()),
                "{path} ended normally or hung: {body:?}"
            );
        }
        for path in ["buckets/whole/export", "buckets/whole/export/csv"] {
            let body = get(path).unwrap().text().unwrap();
            assert_eq!(body.matches(&"x".repeat(200)).count(), 200, "{path}");
        }
"""

DAMAGED_TEST_REPLACEMENT = f"""        // {DAMAGED_TEST_MARKER}: research builds prepare the whole export before
        // the headers, so a damaged database is an error response. CSV export is
        // disabled.
        for (path, status) in [
            ("export", 500),
            ("buckets/damaged/export", 500),
            ("buckets/damaged/export/csv", 403),
            ("buckets/whole/export/csv", 403),
        ] {{
            assert_eq!(get(path).unwrap().status().as_u16(), status, "{{path}}");
        }}
        let response = get("buckets/whole/export").unwrap();
        assert_eq!(response.status().as_u16(), 200);
        let body = response.text().unwrap();
        assert_eq!(body.matches(&"x".repeat(200)).count(), 200);
"""

CLIENT_TEST_MARKER = "RESEARCH_EDITION_CLIENT_EXPORT_TEST"
CLIENT_TEST_NEEDLE = r"""        let all = client.export_all().unwrap();
        assert!(all.buckets.contains_key(&bucketname));
        let export = client.export_bucket(&bucketname).unwrap();
        let exported = export.buckets[&bucketname].clone();
        assert_eq!(exported.events.clone().unwrap().take_inner().len(), 1);

        client.delete_bucket(&bucketname).unwrap();
        client.import_bucket(&exported).unwrap();
        let reimported = client.get_events(&bucketname, None, None, None).unwrap();
        assert_eq!(reimported.len(), 1);
        assert_eq!(reimported[0].timestamp, event.timestamp);
        assert_eq!(reimported[0].duration, event.duration);
        assert_eq!(reimported[0].data, event.data);
"""

CLIENT_TEST_REPLACEMENT = f"""        // {CLIENT_TEST_MARKER}: research exports rewrite bucket identities and
        // hostnames, so the real hostname must not appear, and a sanitized
        // export isn't meant to round-trip into the same database.
        let all = client.export_all().unwrap();
        assert!(!all.buckets.contains_key(&bucketname));
        assert!(all
            .buckets
            .values()
            .all(|bucket| bucket.hostname == "research-participant"));
        if !client.hostname.is_empty() {{
            assert!(all.buckets.keys().all(|key| !key.contains(&client.hostname)));
        }}
        let export = client.export_bucket(&bucketname).unwrap();
        assert_eq!(export.buckets.len(), 1);
        assert!(!export.buckets.contains_key(&bucketname));
        let exported = export.buckets.values().next().unwrap();
        assert_eq!(exported.events.clone().unwrap().take_inner().len(), 1);
"""

# (relative path, [(name, needle, replacement, marker)])
TEST_EDITS: List[Tuple[str, List[Tuple[str, str, str, str]]]] = [
    (
        "aw-server/tests/api.rs",
        [("csv-export test", CSV_TEST_NEEDLE, CSV_TEST_REPLACEMENT, CSV_TEST_MARKER)],
    ),
    (
        "aw-client-rust/tests/test.rs",
        [("client export test", CLIENT_TEST_NEEDLE, CLIENT_TEST_REPLACEMENT, CLIENT_TEST_MARKER)],
    ),
]
DAMAGED_TEST_EDIT = (
    "damaged-export test",
    DAMAGED_TEST_NEEDLE,
    DAMAGED_TEST_REPLACEMENT,
    DAMAGED_TEST_MARKER,
)


def test_edits(util: str) -> List[Tuple[str, List[Tuple[str, str, str, str]]]]:
    """The edits of the upstream tests that belong to this util.rs."""
    if EXPORT_BODY not in util:
        return TEST_EDITS
    (api, edits), *others = TEST_EDITS
    return [(api, edits + [DAMAGED_TEST_EDIT]), *others]


# C: aw-tauri's dependencies on aw-server-rust crates.
TAURI_CARGO_TOML = "aw-tauri/src-tauri/Cargo.toml"
TAURI_SERVER_CRATES = ("aw-server", "aw-datastore", "aw-models")
SERVER_RUST_GIT = "ActivityWatch/aw-server-rust"


def _tauri_manifest_text(path: pathlib.Path) -> str:
    """aw-tauri's Cargo.toml, with aw-server-rust crates taken from the submodule.

    The dependency lines are rewritten rather than overridden with ``[patch]``:
    Cargo only warns about a ``[patch]`` that matches nothing, which would
    silently ship the unsanitized server again.
    """
    text = path.read_text(encoding="utf-8")
    for crate in TAURI_SERVER_CRATES:
        git = (
            f'{crate} = {{ git = "https://github.com/{SERVER_RUST_GIT}.git", '
            'branch = "master" }\n'
        )
        local = f'{crate} = {{ path = "../../aw-server-rust/{crate}" }}\n'
        if local in text:
            continue  # already patched
        count = text.count(git)
        if count != 1:
            raise ValueError(
                f"{path}: expected exactly one {crate} Git dependency, found {count}"
            )
        text = text.replace(git, local, 1)
    if SERVER_RUST_GIT.lower() in text.lower():
        raise ValueError(
            f"{path}: still depends on {SERVER_RUST_GIT} from Git; add the new "
            "crate to TAURI_SERVER_CRATES"
        )
    return text


def _edited_text(path: pathlib.Path, edits: List[Tuple[str, str, str, str]]) -> str:
    """The patched text of ``path``; raises if any anchor isn't found exactly once."""
    text = path.read_text(encoding="utf-8")
    for name, needle, replacement, marker in edits:
        if marker in text:
            continue  # already patched
        count = text.count(needle)
        if count != 1:
            raise ValueError(
                f"{path}: expected exactly one {name} insertion point, found {count}"
            )
        text = text.replace(needle, replacement, 1)
    return text


def patch_tree(repo_root: pathlib.Path, tauri: bool = False) -> None:
    script_dir = pathlib.Path(__file__).resolve().parent
    source = script_dir / "research_edition" / "export_sanitize.rs"
    if not source.is_file():
        raise FileNotFoundError(f"missing sanitizer module: {source}")

    endpoints = (
        repo_root / "aw-server-rust" / "aw-server" / "src" / "endpoints"
    )
    util_rs = endpoints / "util.rs"
    mod_rs = endpoints / "mod.rs"
    dest = endpoints / "export_sanitize.rs"

    for required in (util_rs, mod_rs):
        if not required.is_file():
            raise FileNotFoundError(f"expected Rust export source at {required}")

    # Check every anchor before writing anything, so a missing one leaves the
    # tree untouched and the build fails.
    util = util_rs.read_text(encoding="utf-8")
    util_text = _edited_text(util_rs, util_edits(util))
    mod_text = _edited_text(
        mod_rs,
        [("export-sanitize module", MOD_NEEDLE, MOD_REPLACEMENT, "mod export_sanitize;")],
    )
    server_rust = repo_root / "aw-server-rust"
    patched = []
    for relative, edits in test_edits(util):
        path = server_rust / relative
        if not path.is_file():
            raise FileNotFoundError(f"expected Rust test source at {path}")
        patched.append((path, _edited_text(path, edits)))
    if tauri:
        manifest = repo_root / TAURI_CARGO_TOML
        if not manifest.is_file():
            raise FileNotFoundError(f"expected aw-tauri manifest at {manifest}")
        patched.append((manifest, _tauri_manifest_text(manifest)))
    shutil.copyfile(source, dest)
    util_rs.write_text(util_text, encoding="utf-8")
    mod_rs.write_text(mod_text, encoding="utf-8")
    for path, text in patched:
        path.write_text(text, encoding="utf-8")


def main(argv: Optional[Sequence[str]] = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("repo_root", nargs="?", type=pathlib.Path, default=pathlib.Path.cwd())
    parser.add_argument(
        "--tauri",
        action="store_true",
        help="also build aw-tauri against the patched aw-server-rust submodule",
    )
    args = parser.parse_args(argv)
    repo_root = args.repo_root.resolve()
    try:
        patch_tree(repo_root, tauri=args.tauri)
    except (OSError, ValueError) as error:
        print(f"Error: {error}", file=sys.stderr)
        sys.exit(1)
    print(f"Patched Research Edition export sanitizer under {repo_root / 'aw-server-rust'}")
    if args.tauri:
        print(f"{TAURI_CARGO_TOML} now builds the patched aw-server-rust submodule")


if __name__ == "__main__":
    main()
