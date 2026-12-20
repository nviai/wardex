//! The slice of `<base>/settings.json` the shell reads and, on a first run
//! or while the server is stopped, writes. Every key the shell does not know
//! is kept as it is, in its original order.

use std::fs;
use std::io;
use std::path::Path;

use serde_json::{json, Map, Value};

use crate::paths::{settings_file, write_atomic};

pub const DEFAULT_PORT: u16 = 8000;
pub const LOOPBACK: &str = "127.0.0.1";
pub const SUPPORTED_LANGUAGES: [&str; 2] = ["en", "vi"];

#[derive(Clone, Debug, Default, PartialEq)]
pub struct SettingsSlice {
    pub host: Option<String>,
    pub port: Option<i64>,
    pub auto_start_on_launch: Option<bool>,
    pub api_key: Option<String>,
    pub model_dirs: Option<Vec<String>>,
    pub model_dir: Option<String>,
    pub ui_language: Option<String>,
}

impl SettingsSlice {
    /// The API key, or `None` when it is missing or empty.
    pub fn api_key(&self) -> Option<&str> {
        self.api_key.as_deref().filter(|k| !k.is_empty())
    }
}

pub fn has_existing_config(base: &Path) -> bool {
    settings_file(base).is_file()
}

/// A missing file is an empty slice. A file that is not a JSON object is an
/// error, so a damaged file is never silently replaced by defaults.
pub fn read_settings(base: &Path) -> io::Result<SettingsSlice> {
    let Some(root) = read_root(base)? else {
        return Ok(SettingsSlice::default());
    };
    let section = |name: &str| root.get(name).and_then(Value::as_object);
    let server = section("server");
    let string = |map: Option<&Map<String, Value>>, key: &str| {
        map.and_then(|m| m.get(key))
            .and_then(Value::as_str)
            .map(str::to_owned)
    };
    Ok(SettingsSlice {
        // `host` is the server's key. `bind_address` is read for builds that
        // briefly wrote it.
        host: string(server, "host").or_else(|| string(server, "bind_address")),
        port: server.and_then(|m| m.get("port")).and_then(Value::as_i64),
        auto_start_on_launch: server
            .and_then(|m| m.get("auto_start_on_launch"))
            .and_then(Value::as_bool),
        api_key: string(section("auth"), "api_key"),
        model_dirs: section("model")
            .and_then(|m| m.get("model_dirs"))
            .and_then(Value::as_array)
            .map(|items| {
                items
                    .iter()
                    .filter_map(Value::as_str)
                    .map(str::to_owned)
                    .collect()
            }),
        model_dir: string(section("model"), "model_dir"),
        ui_language: string(section("ui"), "language"),
    })
}

fn read_root(base: &Path) -> io::Result<Option<Map<String, Value>>> {
    let file = settings_file(base);
    let raw = match fs::read(&file) {
        Ok(raw) => raw,
        Err(err) if err.kind() == io::ErrorKind::NotFound => return Ok(None),
        Err(err) => return Err(err),
    };
    match serde_json::from_slice::<Value>(&raw) {
        Ok(Value::Object(map)) => Ok(Some(map)),
        Ok(_) => Err(io::Error::new(
            io::ErrorKind::InvalidData,
            format!("{} is not a JSON object", file.display()),
        )),
        Err(err) => Err(io::Error::new(
            io::ErrorKind::InvalidData,
            format!("{}: {err}", file.display()),
        )),
    }
}

fn write_root(base: &Path, root: Map<String, Value>) -> io::Result<()> {
    let mut out = serde_json::to_vec_pretty(&Value::Object(root))?;
    out.push(b'\n');
    write_atomic(&settings_file(base), &out)
}

fn object_entry<'a>(root: &'a mut Map<String, Value>, key: &str) -> &'a mut Map<String, Value> {
    let slot = root.entry(key.to_owned()).or_insert_with(|| json!({}));
    if !slot.is_object() {
        *slot = json!({});
    }
    slot.as_object_mut().expect("just made an object")
}

/// What the first-run setup collects.
#[derive(Clone, Debug, PartialEq)]
pub struct FirstRun {
    pub port: u16,
    pub model_dir: String,
    pub api_key: String,
}

/// Write the first-run choices. The server is bound to this machine only;
/// opening it to the network is a later, deliberate change in Settings.
pub fn write_first_run(base: &Path, first: &FirstRun) -> io::Result<()> {
    fs::create_dir_all(base)?;
    let mut root = read_root(base)?.unwrap_or_default();

    let server = object_entry(&mut root, "server");
    server.insert("host".into(), json!(LOOPBACK));
    server.remove("bind_address");
    server.insert("port".into(), json!(first.port));
    server
        .entry("auto_start_on_launch".to_owned())
        .or_insert(json!(true));

    object_entry(&mut root, "auth").insert("api_key".into(), json!(first.api_key));

    let model = object_entry(&mut root, "model");
    model.insert("model_dirs".into(), json!([first.model_dir]));
    model.insert("model_dir".into(), json!(first.model_dir));

    object_entry(&mut root, "huggingface")
        .entry("endpoint".to_owned())
        .or_insert(json!(""));

    root.entry("version".to_owned()).or_insert(json!("1.0"));
    write_root(base, root)
}

/// Change only the port, for recovering from a port another program holds.
/// Only for use while the server is stopped; a running server owns the file.
pub fn write_port(base: &Path, port: u16) -> io::Result<()> {
    let mut root = read_root(base)?.unwrap_or_default();
    object_entry(&mut root, "server").insert("port".into(), json!(port));
    write_root(base, root)
}

pub fn default_model_dir(base: &Path) -> String {
    base.join("models").to_string_lossy().into_owned()
}

/// A bind address such as `0.0.0.0` is not something to connect to. Returns
/// the host a client on this machine should use.
pub fn connectable_host(bind_address: &str) -> String {
    let first = bind_address
        .split(',')
        .map(str::trim)
        .find(|part| !part.is_empty())
        .unwrap_or("");
    let host = first
        .strip_prefix('[')
        .and_then(|h| h.strip_suffix(']'))
        .unwrap_or(first);
    match host.to_ascii_lowercase().as_str() {
        "" | "0.0.0.0" | "::" | "localhost" | LOOPBACK => LOOPBACK.to_owned(),
        _ => host.to_owned(),
    }
}

pub fn http_url(host: &str, port: u16, path: &str) -> String {
    let host = host.trim();
    let host = host
        .strip_prefix('[')
        .and_then(|h| h.strip_suffix(']'))
        .unwrap_or(host);
    let path = if path.is_empty() || path.starts_with('/') {
        path.to_owned()
    } else {
        format!("/{path}")
    };
    if host.contains(':') {
        format!("http://[{}]:{port}{path}", host.replace('%', "%25"))
    } else {
        format!("http://{host}:{port}{path}")
    }
}

/// The dashboard URL that signs the window in with the server's own key and
/// then lands on `redirect`, which must be a path under `/admin`.
pub fn auto_login_url(host: &str, port: u16, api_key: Option<&str>, redirect: &str) -> String {
    let mut url = http_url(host, port, "/admin/auto-login");
    url.push_str("?redirect=");
    url.push_str(&percent_encode(redirect));
    if let Some(key) = api_key.filter(|k| !k.is_empty()) {
        url.push_str("&key=");
        url.push_str(&percent_encode(key));
    }
    url
}

/// Encode everything except unreserved characters. `+` must be escaped too:
/// servers read a bare `+` in a query as a space.
pub fn percent_encode(value: &str) -> String {
    let mut out = String::with_capacity(value.len());
    for byte in value.bytes() {
        match byte {
            b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'-' | b'.' | b'_' | b'~' => {
                out.push(byte as char)
            }
            other => out.push_str(&format!("%{other:02X}")),
        }
    }
    out
}

/// Same rule as the server and the web login page: at least 4 printable
/// ASCII characters, no whitespace.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum KeyProblem {
    TooShort,
    Whitespace,
    NotPrintableAscii,
}

pub fn check_api_key(key: &str) -> Result<(), KeyProblem> {
    if key.chars().count() < 4 {
        return Err(KeyProblem::TooShort);
    }
    if key.chars().any(char::is_whitespace) {
        return Err(KeyProblem::Whitespace);
    }
    if !key.chars().all(|c| (' '..'\u{7f}').contains(&c)) {
        return Err(KeyProblem::NotPrintableAscii);
    }
    Ok(())
}

const KEY_PREFIX: &str = "sk-wardex-";
const KEY_ALPHABET: &[u8] = b"abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789";
const KEY_BODY_LEN: usize = 24;

/// `sk-wardex-` plus 24 random letters and digits (about 143 bits).
pub fn random_api_key() -> String {
    let mut key = String::from(KEY_PREFIX);
    // Rejection sampling keeps every character equally likely.
    let limit = 256 - (256 % KEY_ALPHABET.len());
    let mut buf = [0u8; 64];
    let mut made = 0;
    while made < KEY_BODY_LEN {
        getrandom::fill(&mut buf).expect("the system random source is unavailable");
        for byte in buf {
            if (byte as usize) < limit && made < KEY_BODY_LEN {
                key.push(KEY_ALPHABET[byte as usize % KEY_ALPHABET.len()] as char);
                made += 1;
            }
        }
    }
    key
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn missing_file_is_an_empty_slice_and_damage_is_an_error() {
        let dir = tempfile::tempdir().unwrap();
        assert_eq!(read_settings(dir.path()).unwrap(), SettingsSlice::default());
        assert!(!has_existing_config(dir.path()));

        fs::write(settings_file(dir.path()), "[1, 2").unwrap();
        assert!(read_settings(dir.path()).is_err());
        fs::write(settings_file(dir.path()), "[1, 2]").unwrap();
        assert!(read_settings(dir.path()).is_err());
        // A damaged file is not overwritten by a port change either.
        assert!(write_port(dir.path(), 9000).is_err());
        assert_eq!(fs::read_to_string(settings_file(dir.path())).unwrap(), "[1, 2]");
    }

    #[test]
    fn reads_the_slice_and_falls_back_to_bind_address() {
        let dir = tempfile::tempdir().unwrap();
        fs::write(
            settings_file(dir.path()),
            r#"{"server": {"bind_address": "0.0.0.0", "port": 8123, "auto_start_on_launch": false},
                "auth": {"api_key": ""}, "model": {"model_dirs": ["/m1", "/m2"]},
                "ui": {"language": "vi"}}"#,
        )
        .unwrap();
        let slice = read_settings(dir.path()).unwrap();
        assert_eq!(slice.host.as_deref(), Some("0.0.0.0"));
        assert_eq!(slice.port, Some(8123));
        assert_eq!(slice.auto_start_on_launch, Some(false));
        assert_eq!(slice.api_key(), None);
        assert_eq!(slice.model_dirs, Some(vec!["/m1".to_owned(), "/m2".to_owned()]));
        assert_eq!(slice.ui_language.as_deref(), Some("vi"));
    }

    #[test]
    fn first_run_keeps_unknown_keys_and_their_order() {
        let dir = tempfile::tempdir().unwrap();
        fs::write(
            settings_file(dir.path()),
            r#"{"zeta": 1, "server": {"bind_address": "0.0.0.0", "log_level": "debug"},
                "huggingface": {"endpoint": "https://mirror.example"}, "alpha": {"x": true}}"#,
        )
        .unwrap();
        let first = FirstRun {
            port: 8111,
            model_dir: "/models".into(),
            api_key: "sk-wardex-abc".into(),
        };
        write_first_run(dir.path(), &first).unwrap();

        let root: Value =
            serde_json::from_str(&fs::read_to_string(settings_file(dir.path())).unwrap()).unwrap();
        let keys: Vec<&String> = root.as_object().unwrap().keys().collect();
        assert_eq!(keys[..4], ["zeta", "server", "huggingface", "alpha"]);
        assert_eq!(root["zeta"], 1);
        assert_eq!(root["alpha"]["x"], true);
        assert_eq!(root["server"]["host"], LOOPBACK);
        assert_eq!(root["server"]["port"], 8111);
        assert_eq!(root["server"]["log_level"], "debug");
        assert!(root["server"].get("bind_address").is_none());
        assert_eq!(root["server"]["auto_start_on_launch"], true);
        assert_eq!(root["auth"]["api_key"], "sk-wardex-abc");
        assert_eq!(root["model"]["model_dirs"], json!(["/models"]));
        assert_eq!(root["model"]["model_dir"], "/models");
        assert_eq!(root["huggingface"]["endpoint"], "https://mirror.example");
        assert_eq!(root["version"], "1.0");

        write_port(dir.path(), 8222).unwrap();
        let slice = read_settings(dir.path()).unwrap();
        assert_eq!(slice.port, Some(8222));
        assert_eq!(slice.api_key(), Some("sk-wardex-abc"));
    }

    #[test]
    fn connectable_host_maps_wildcards_to_loopback() {
        for bind in ["", "0.0.0.0", "::", "[::]", "localhost", "LOCALHOST", " 0.0.0.0 , 10.0.0.2"] {
            assert_eq!(connectable_host(bind), LOOPBACK, "{bind:?}");
        }
        assert_eq!(connectable_host("192.168.1.9"), "192.168.1.9");
        assert_eq!(connectable_host("[fe80::1]"), "fe80::1");
        assert_eq!(connectable_host("studio.lan, 0.0.0.0"), "studio.lan");
    }

    #[test]
    fn urls() {
        assert_eq!(http_url("127.0.0.1", 8000, ""), "http://127.0.0.1:8000");
        assert_eq!(http_url("127.0.0.1", 8000, "health"), "http://127.0.0.1:8000/health");
        assert_eq!(http_url("fe80::1%en0", 80, "/x"), "http://[fe80::1%25en0]:80/x");
        assert_eq!(
            auto_login_url("127.0.0.1", 8000, Some("a+b/c d"), "/admin/dashboard?tab=settings"),
            "http://127.0.0.1:8000/admin/auto-login?redirect=%2Fadmin%2Fdashboard%3Ftab%3Dsettings&key=a%2Bb%2Fc%20d"
        );
        assert_eq!(
            auto_login_url("127.0.0.1", 8000, Some(""), "/admin/chat"),
            "http://127.0.0.1:8000/admin/auto-login?redirect=%2Fadmin%2Fchat"
        );
    }

    #[test]
    fn api_key_rules_and_generator() {
        assert_eq!(check_api_key("abc"), Err(KeyProblem::TooShort));
        assert_eq!(check_api_key("ab cd"), Err(KeyProblem::Whitespace));
        assert_eq!(check_api_key("khoá-bí-mật"), Err(KeyProblem::NotPrintableAscii));
        assert_eq!(check_api_key("abcd"), Ok(()));

        let one = random_api_key();
        let two = random_api_key();
        assert_ne!(one, two);
        assert!(one.starts_with(KEY_PREFIX));
        assert_eq!(one.len(), KEY_PREFIX.len() + KEY_BODY_LEN);
        assert!(one[KEY_PREFIX.len()..].bytes().all(|b| b.is_ascii_alphanumeric()));
        assert_eq!(check_api_key(&one), Ok(()));
    }
}
