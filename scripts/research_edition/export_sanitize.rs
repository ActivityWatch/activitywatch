//! Research Edition `/api/0/export` sanitizer.
//!
//! Copied into `aw-server` only by `scripts/patch_research_edition_export.py`
//! when `AW_RESEARCH_EDITION=true`. Standard builds never see this module.
//!
//! Two jobs:
//! 1. Fail closed if currentwindow events still carry raw titles or any event
//!    carries a URL. Application names are approved study variables.
//! 2. Rewrite each exported bucket's map key, embedded `id`, and `hostname`
//!    so the real machine name never leaves the device. Colliding sanitized
//!    IDs fail the export rather than silently merging two machines.

use std::collections::HashMap;
use std::path::{Path, PathBuf};

use aw_models::{Bucket, BucketsExport, TryVec};
use serde_json::Value;

pub const SANITIZED_HOSTNAME: &str = "research-participant";

/// The built-in study's categories plus the two "Excluded" spellings the watcher
/// writes. A study with its own map adds its names through the watcher config,
/// see [`configured_categories`]. Keep in sync with `scripts/patch_research_edition_config.py`.
const STUDY_CATEGORIES: &[&str] = &[
    "Sensitive / Excluded",
    "Music & Audio",
    "Video Streaming",
    "Games",
    "Travel & Mobility",
    "Search & Navigation",
    "News & Current Affairs",
    "Social Networking",
    "Messaging",
    "Email",
    "AI Chatbots & Assistants",
    "Work & Productivity",
    "Education & Learning",
    "Shopping - Goods",
    "Shopping - Groceries & Food",
    "Banking & Finance",
    "Public Services",
    "Excluded",
    "excluded",
];

/// Ends every refusal. The database is the only copy of the study data, so the
/// message must never suggest deleting it.
const KEEP_DATA: &str = "Your recorded data is still on this computer. \
     Don't uninstall ActivityWatch or delete its data. Send this message to the study team.";

pub fn sanitize_buckets_export(export: BucketsExport) -> Result<BucketsExport, String> {
    sanitize_with_categories(export, &configured_categories())
}

/// `configured` are category names accepted besides [`STUDY_CATEGORIES`].
fn sanitize_with_categories(
    export: BucketsExport,
    configured: &[String],
) -> Result<BucketsExport, String> {
    let mut checked = HashMap::new();
    for (key, mut bucket) in export.buckets {
        reject_unfiltered(&mut bucket, configured)?;
        checked.insert(key, bucket);
    }
    rewrite_identities(checked)
}

/// Category names from `research_category_map` in the window watcher's config.
/// Empty if there is no such file or it can't be read, so that only the built-in
/// names are accepted.
fn configured_categories() -> Vec<String> {
    let Some(root) = crate::dirs::user_config_root() else {
        return Vec::new();
    };
    let path = watcher_config_path(&root, &crate::dirs::appname(), cfg!(windows));
    match std::fs::read(&path) {
        Ok(config) => categories_from_config(&decode_config(config)).unwrap_or_else(|err| {
            warn!("Ignoring study categories in {}: {err}", path.display());
            Vec::new()
        }),
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => Vec::new(),
        Err(err) => {
            warn!("Failed to read {}: {err}", path.display());
            Vec::new()
        }
    }
}

/// Prefer UTF-8 (including Notepad's BOM), as aw_core does. For legacy Windows
/// files use the system code page, not Latin-1: punctuation differs in CP1252,
/// and other Windows installations may use a different code page altogether.
fn decode_config(config: Vec<u8>) -> String {
    let text = String::from_utf8(config).unwrap_or_else(|err| decode_system_config(err.as_bytes()));
    text.trim_start_matches('\u{feff}').to_string()
}

#[cfg(not(windows))]
fn decode_system_config(_config: &[u8]) -> String {
    // The Unix watcher expects UTF-8; don't invent names from invalid bytes.
    String::new()
}

#[cfg(windows)]
#[link(name = "kernel32")]
extern "system" {
    fn MultiByteToWideChar(
        code_page: u32,
        flags: u32,
        input: *const u8,
        input_len: i32,
        output: *mut u16,
        output_len: i32,
    ) -> i32;
    #[cfg(test)]
    fn GetACP() -> u32;
}

#[cfg(windows)]
fn decode_system_config(config: &[u8]) -> String {
    let Ok(input_len) = i32::try_from(config.len()) else {
        return String::new();
    };
    // CP_ACP = 0 selects the same system encoding as Python's legacy open().
    // MB_ERR_INVALID_CHARS = 8 refuses malformed input rather than replacing it.
    unsafe {
        let len = MultiByteToWideChar(0, 8, config.as_ptr(), input_len, std::ptr::null_mut(), 0);
        if len <= 0 {
            return String::new();
        }
        let mut wide = vec![0u16; len as usize];
        if MultiByteToWideChar(0, 8, config.as_ptr(), input_len, wide.as_mut_ptr(), len) != len {
            return String::new();
        }
        String::from_utf16(&wide).unwrap_or_default()
    }
}

/// Where aw-watcher-window keeps its config. It is a Python module, and on
/// Windows those have the app name twice in the path (platformdirs also uses it
/// as the author), unlike this server's own config dir.
fn watcher_config_path(root: &Path, appname: &str, windows: bool) -> PathBuf {
    let mut dir = root.join(appname);
    if windows {
        dir.push(appname);
    }
    dir.join("aw-watcher-window").join("aw-watcher-window.toml")
}

fn categories_from_config(config: &str) -> Result<Vec<String>, toml::de::Error> {
    let config: toml::Table = toml::from_str(config)?;
    let map = config
        .get("aw-watcher-window")
        .and_then(|section| section.get("research_category_map"))
        .and_then(toml::Value::as_table);
    Ok(map
        .into_iter()
        .flat_map(|map| map.values())
        .filter_map(toml::Value::as_str)
        .map(|name| name.trim().to_string())
        .filter(|name| !name.is_empty())
        .collect())
}

fn reject_unfiltered(bucket: &mut Bucket, configured: &[String]) -> Result<(), String> {
    let Some(events) = bucket.events.take() else {
        return Ok(());
    };
    let inner = events.take_inner();
    for event in &inner {
        if let Some(reason) = unfiltered_reason(&bucket._type, &event.data, configured) {
            bucket.events = Some(TryVec::new(inner));
            return Err(format!(
                "Research Edition export refused: bucket type '{}' client '{}' contains unfiltered event data ({reason}). {KEEP_DATA}",
                bucket._type, bucket.client
            ));
        }
    }
    bucket.events = Some(TryVec::new(inner));
    Ok(())
}

fn unfiltered_reason(
    bucket_type: &str,
    data: &serde_json::Map<String, Value>,
    configured: &[String],
) -> Option<&'static str> {
    if data.contains_key("url") {
        return Some("url field");
    }
    if bucket_type != "currentwindow" {
        return None;
    }
    if let Some(title) = data.get("title").and_then(Value::as_str) {
        if !is_study_category(title, configured) {
            return Some("non-category window title");
        }
    }
    None
}

fn is_study_category(value: &str, configured: &[String]) -> bool {
    let trimmed = value.trim();
    STUDY_CATEGORIES
        .iter()
        .copied()
        .chain(configured.iter().map(String::as_str))
        .any(|category| category.eq_ignore_ascii_case(trimmed))
}

fn rewrite_identities(buckets: HashMap<String, Bucket>) -> Result<BucketsExport, String> {
    let mut out: HashMap<String, Bucket> = HashMap::new();
    for (key, mut bucket) in buckets {
        let original_id = if bucket.id.is_empty() {
            key.clone()
        } else {
            bucket.id.clone()
        };
        let sanitized_id = sanitize_id(&original_id, &bucket.hostname);
        let sanitized_key = sanitize_id(&key, &bucket.hostname);
        if sanitized_id != sanitized_key {
            return Err(format!(
                "Research Edition export refused: bucket key and embedded id sanitize to different identities. {KEEP_DATA}"
            ));
        }
        if out.contains_key(&sanitized_key) {
            return Err(format!(
                "Research Edition export refused: two buckets map to the same sanitized identity '{sanitized_key}'. \
                 This usually means data from more than one machine is in the same database. {KEEP_DATA}"
            ));
        }
        bucket.id = sanitized_key.clone();
        bucket.hostname = SANITIZED_HOSTNAME.to_string();
        out.insert(sanitized_key, bucket);
    }
    Ok(BucketsExport { buckets: out })
}

pub(crate) fn sanitize_id(id: &str, hostname: &str) -> String {
    if hostname.is_empty() {
        return id.to_string();
    }
    if id == hostname {
        return SANITIZED_HOSTNAME.to_string();
    }
    let suffix = format!("_{hostname}");
    if let Some(prefix) = id.strip_suffix(suffix.as_str()) {
        return format!("{prefix}_{SANITIZED_HOSTNAME}");
    }
    if id.contains(hostname) {
        return id.replace(hostname, SANITIZED_HOSTNAME);
    }
    id.to_string()
}

#[cfg(test)]
mod tests {
    use super::*;
    use aw_models::{BucketMetadata, Event, TryVec};
    use chrono::{Duration, TimeZone, Utc};
    use serde_json::{json, Map};

    fn ts() -> chrono::DateTime<Utc> {
        Utc.with_ymd_and_hms(2026, 8, 24, 12, 0, 0).unwrap()
    }

    fn event(data: serde_json::Value) -> Event {
        Event {
            id: None,
            timestamp: ts(),
            duration: Duration::seconds(1),
            data: data.as_object().cloned().unwrap_or_else(Map::new),
        }
    }

    fn bucket(
        id: &str,
        hostname: &str,
        bucket_type: &str,
        client: &str,
        events: Vec<Event>,
    ) -> Bucket {
        Bucket {
            bid: None,
            id: id.to_string(),
            _type: bucket_type.to_string(),
            client: client.to_string(),
            hostname: hostname.to_string(),
            created: None,
            data: Map::new(),
            metadata: BucketMetadata::default(),
            events: Some(TryVec::new(events)),
            last_updated: None,
        }
    }

    fn export_of(buckets: Vec<Bucket>) -> BucketsExport {
        BucketsExport {
            buckets: buckets.into_iter().map(|b| (b.id.clone(), b)).collect(),
        }
    }

    #[test]
    fn rewrites_key_id_and_hostname_together() {
        let host = "Participant-Alice-MacBook";
        let original = export_of(vec![
            bucket(
                &format!("aw-watcher-window_{host}"),
                host,
                "currentwindow",
                "aw-watcher-window",
                vec![event(json!({"app": "Excluded"}))],
            ),
            bucket(
                &format!("aw-watcher-afk_{host}"),
                host,
                "afkstatus",
                "aw-watcher-afk",
                vec![event(json!({"status": "afk"}))],
            ),
        ]);

        let sanitized = sanitize_with_categories(original, &[]).unwrap();
        let window_id = format!("aw-watcher-window_{SANITIZED_HOSTNAME}");
        let afk_id = format!("aw-watcher-afk_{SANITIZED_HOSTNAME}");

        assert_eq!(sanitized.buckets.len(), 2);
        let window = sanitized.buckets.get(&window_id).unwrap();
        assert_eq!(window.id, window_id);
        assert_eq!(window.hostname, SANITIZED_HOSTNAME);
        assert_eq!(
            window.events.as_ref().unwrap().clone().take_inner()[0].data,
            json!({"app": "Excluded"}).as_object().unwrap().clone()
        );

        let afk = sanitized.buckets.get(&afk_id).unwrap();
        assert_eq!(afk.id, afk_id);
        assert_eq!(afk.hostname, SANITIZED_HOSTNAME);
        assert_eq!(
            afk.events.as_ref().unwrap().clone().take_inner()[0].data,
            json!({"status": "afk"}).as_object().unwrap().clone()
        );

        let dump = serde_json::to_string(&sanitized).unwrap();
        assert!(
            !dump.contains(host),
            "real hostname must not appear in export JSON"
        );
        assert_eq!(dump.matches(SANITIZED_HOSTNAME).count(), 6); // key + id + hostname, twice
    }

    #[test]
    fn collision_of_two_hostnames_fails_closed() {
        let original = export_of(vec![
            bucket(
                "aw-watcher-window_host-a",
                "host-a",
                "currentwindow",
                "aw-watcher-window",
                vec![event(json!({"app": "Excluded"}))],
            ),
            bucket(
                "aw-watcher-window_host-b",
                "host-b",
                "currentwindow",
                "aw-watcher-window",
                vec![event(json!({"app": "Excluded"}))],
            ),
        ]);

        let err = match sanitize_with_categories(original, &[]) {
            Err(err) => err,
            Ok(_) => panic!("expected hostname collision to fail closed"),
        };
        assert!(err.contains("same sanitized identity"));
        assert!(!err.contains("host-a"));
        assert!(!err.contains("host-b"));
    }

    #[test]
    fn unfiltered_title_fails_closed() {
        let original = export_of(vec![bucket(
            "aw-watcher-window_host",
            "host",
            "currentwindow",
            "aw-watcher-window",
            vec![event(json!({"app": "Code", "title": "secret.rs"}))],
        )]);

        let err = match sanitize_with_categories(original, &[]) {
            Err(err) => err,
            Ok(_) => panic!("expected unfiltered title to fail closed"),
        };
        assert!(err.contains("unfiltered"));
        assert!(err.contains("Don't uninstall ActivityWatch or delete its data"));
        assert!(!err.contains("secret.rs"));
        assert!(!err.contains("Code"));
    }

    const STUDY_CONFIG: &str = r#"
[aw-watcher-window]
research_enabled = true

[aw-watcher-window.research_category_map]
"vrt nws" = "News"
"youtube.com" = "Youtube"
"broken" = 3
"blank" = " "
"#;

    fn browser_export(title: &str) -> BucketsExport {
        export_of(vec![bucket(
            "aw-watcher-window_host",
            "host",
            "currentwindow",
            "aw-watcher-window",
            vec![event(json!({"app": "Firefox", "title": title}))],
        )])
    }

    #[test]
    fn categories_from_the_study_config_are_allowed() {
        let configured = categories_from_config(STUDY_CONFIG).unwrap();
        for title in ["News", "Youtube", "excluded", "Video Streaming"] {
            assert!(
                sanitize_with_categories(browser_export(title), &configured).is_ok(),
                "{title}"
            );
        }
        // Raw titles, and patterns of the map, are still refused
        for title in ["VRT NWS - Hoofdpunten", "vrt nws", "secret.rs", ""] {
            assert!(
                sanitize_with_categories(browser_export(title), &configured).is_err(),
                "{title}"
            );
        }
        // Without the config, only the built-in names are allowed
        assert!(sanitize_with_categories(browser_export("News"), &[]).is_err());
    }

    #[test]
    fn legacy_windows_punctuation_matches_exported_titles() {
        let text = "[aw-watcher-window.research_category_map]\n\"shop\" = \"Shopping – Goods\"\n\"tv\" = \"Kids’ TV\"\n";
        let bytes = text
            .replace('–', "\u{0096}")
            .replace('’', "\u{0092}")
            .chars()
            .map(|c| c as u8)
            .collect();
        let configured = categories_from_config(&decode_config(bytes)).unwrap();
        #[cfg(windows)]
        {
            // These bytes are CP1252; another system code page need not accept them.
            if unsafe { GetACP() } == 1252 {
                for title in ["Shopping – Goods", "Kids’ TV"] {
                    assert!(
                        sanitize_with_categories(browser_export(title), &configured).is_ok(),
                        "{title}"
                    );
                }
                assert!(sanitize_with_categories(
                    browser_export("Private shopping receipt"),
                    &configured
                )
                .is_err());
            }
        }
        #[cfg(not(windows))]
        assert!(
            configured.is_empty(),
            "the Unix watcher refuses non-UTF-8 config"
        );
    }

    #[test]
    fn config_in_any_encoding_keeps_its_categories() {
        let text = "[aw-watcher-window.research_category_map]\n\"café\" = \"Économie\"\n\"vrt\" = \"News\"\n";
        let latin1: Vec<u8> = text.chars().map(|c| c as u8).collect();
        let with_bom = [b"\xef\xbb\xbf", text.as_bytes()].concat();
        #[cfg(windows)]
        if unsafe { GetACP() } == 1252 {
            let names = categories_from_config(&decode_config(latin1)).unwrap();
            assert!(names.contains(&"Économie".to_string()));
        }
        #[cfg(not(windows))]
        assert!(decode_config(latin1).is_empty());
        for bytes in [text.as_bytes().to_vec(), with_bom] {
            let names = categories_from_config(&decode_config(bytes)).unwrap();
            assert!(names.contains(&"Économie".to_string()), "{names:?}");
            assert!(names.contains(&"News".to_string()), "{names:?}");
        }
    }

    #[test]
    fn config_without_a_usable_map_adds_no_categories() {
        for config in [
            "",
            "[aw-watcher-window]\n",
            "[aw-watcher-window]\nresearch_category_map = \"News\"\n",
        ] {
            assert!(categories_from_config(config).unwrap().is_empty());
        }
        assert!(categories_from_config("[aw-watcher-window").is_err());
    }

    #[test]
    fn watcher_config_path_matches_the_python_watcher() {
        let file = "aw-watcher-window/aw-watcher-window.toml";
        let root = Path::new("root");
        assert_eq!(
            watcher_config_path(root, "activitywatch-research", false),
            root.join("activitywatch-research").join(file)
        );
        assert_eq!(
            watcher_config_path(root, "activitywatch-research", true),
            root.join("activitywatch-research/activitywatch-research")
                .join(file)
        );
    }

    #[test]
    fn unfiltered_url_fails_closed_even_outside_window_buckets() {
        let original = export_of(vec![bucket(
            "aw-watcher-web_host",
            "host",
            "web.tab.current",
            "aw-watcher-web",
            vec![event(
                json!({"url": "https://mail.example/inbox", "title": "Inbox"}),
            )],
        )]);

        let err = match sanitize_with_categories(original, &[]) {
            Err(err) => err,
            Ok(_) => panic!("expected url field to fail closed"),
        };
        assert!(err.contains("url field"));
        assert!(!err.contains("mail.example"));
    }

    #[test]
    fn retained_non_browser_app_name_is_allowed() {
        let original = export_of(vec![bucket(
            "aw-watcher-window_host",
            "host",
            "currentwindow",
            "aw-watcher-window",
            vec![event(json!({"app": "Microsoft Word"}))],
        )]);

        let sanitized = sanitize_with_categories(original, &[]).unwrap();
        let bucket = sanitized
            .buckets
            .get(&format!("aw-watcher-window_{SANITIZED_HOSTNAME}"))
            .unwrap();
        assert_eq!(
            bucket.events.as_ref().unwrap().clone().take_inner()[0].data,
            json!({"app": "Microsoft Word"})
                .as_object()
                .unwrap()
                .clone()
        );
    }

    #[test]
    fn browser_event_with_classified_title_is_allowed() {
        let original = export_of(vec![bucket(
            "aw-watcher-window_host",
            "host",
            "currentwindow",
            "aw-watcher-window",
            vec![event(
                json!({"app": "Firefox", "title": "Work & Productivity"}),
            )],
        )]);

        let sanitized = sanitize_with_categories(original, &[]).unwrap();
        let bucket = sanitized
            .buckets
            .get(&format!("aw-watcher-window_{SANITIZED_HOSTNAME}"))
            .unwrap();
        assert_eq!(
            bucket.events.as_ref().unwrap().clone().take_inner()[0].data,
            json!({"app": "Firefox", "title": "Work & Productivity"})
                .as_object()
                .unwrap()
                .clone()
        );
    }

    #[test]
    fn sanitize_id_replaces_suffix_and_embedded_hostname() {
        assert_eq!(
            sanitize_id(
                "aw-watcher-window_Participant-Alice-MacBook",
                "Participant-Alice-MacBook"
            ),
            format!("aw-watcher-window_{SANITIZED_HOSTNAME}")
        );
        assert_eq!(
            sanitize_id("Participant-Alice-MacBook", "Participant-Alice-MacBook"),
            SANITIZED_HOSTNAME
        );
        assert_eq!(sanitize_id("id1", "hostname"), "id1");
        assert_eq!(sanitize_id("keep_me", ""), "keep_me");
    }
}
