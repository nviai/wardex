//! The agent hooks kill switch: `<base>/agent_hooks.paused`.
//!
//! Mirrors wardex/agent_hooks/config.py (`PAUSE_FILENAME`, `set_hooks_paused`).
//! While the file exists, command hooks return at once without calling the
//! server, and the server answers "no opinion" to HTTP hooks. The tray item
//! writes the file itself, so pausing works while the server is stopped or
//! hung, which is the reason a kill switch exists.
//!
//! `agent_hooks.json` belongs to the server and the CLI; it is only read
//! here, to decide whether the tray item is worth showing.

use std::fs;
use std::io;
use std::path::{Path, PathBuf};
use std::time::{SystemTime, UNIX_EPOCH};

use serde_json::{json, Value};

use crate::paths::write_atomic;

const PAUSE_FILE: &str = "agent_hooks.paused";
const SETTINGS_FILE: &str = "agent_hooks.json";

/// What the tray shows: hidden until hooks are in use (switched on, or
/// installed in an agent), but always shown while paused so the user can
/// resume.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct MenuState {
    pub visible: bool,
    pub paused: bool,
}

pub fn marker(base: &Path) -> PathBuf {
    base.join(PAUSE_FILE)
}

pub fn is_paused(base: &Path) -> bool {
    marker(base).exists()
}

/// Create (pause) or remove (resume) the marker. Doing either twice is fine.
pub fn set_paused(paused: bool, base: &Path) -> io::Result<()> {
    let file = marker(base);
    if !paused {
        return match fs::remove_file(&file) {
            Err(err) if err.kind() != io::ErrorKind::NotFound => Err(err),
            _ => Ok(()),
        };
    }
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0);
    let body = json!({ "paused_at": now, "by": "app" });
    write_atomic(&file, body.to_string().as_bytes())?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let _ = fs::set_permissions(&file, fs::Permissions::from_mode(0o600));
    }
    Ok(())
}

/// The master switch in agent_hooks.json. Missing or unreadable means off.
pub fn master_enabled(base: &Path) -> bool {
    let Some(root) = read_json(&base.join(SETTINGS_FILE)) else {
        return false;
    };
    match root.get("enabled") {
        Some(Value::Bool(flag)) => *flag,
        Some(Value::String(text)) => {
            matches!(text.to_ascii_lowercase().as_str(), "1" | "true" | "yes" | "on")
        }
        _ => false,
    }
}

/// The agent config files the installer writes (install.py `AGENT_FILES`).
fn agent_config_files(home: &Path) -> [PathBuf; 2] {
    [
        home.join(".claude/settings.json"),
        home.join(".codex/hooks.json"),
    ]
}

/// True when an agent config holds a Wardex hook handler.
pub fn hooks_installed(home: &Path) -> bool {
    agent_config_files(home).iter().any(|file| {
        let Some(root) = read_json(file) else {
            return false;
        };
        let Some(hooks) = root.get("hooks").and_then(Value::as_object) else {
            return false;
        };
        hooks.values().any(|groups| {
            groups.as_array().into_iter().flatten().any(|group| {
                group
                    .get("hooks")
                    .and_then(Value::as_array)
                    .into_iter()
                    .flatten()
                    .any(is_wardex_handler)
            })
        })
    })
}

/// Same test as install.py `is_wardex_handler`: a command that runs
/// `wardex ... hook ... --agent`, or an HTTP hook pointing at `/v1/hooks/`.
pub fn is_wardex_handler(handler: &Value) -> bool {
    let text = |key: &str| handler.get(key).and_then(Value::as_str).unwrap_or("");
    match text("type") {
        "http" => text("url").contains("/v1/hooks/"),
        "command" => {
            let mut parts = vec![text("command").to_owned()];
            if let Some(args) = handler.get("args").and_then(Value::as_array) {
                parts.extend(args.iter().map(|arg| match arg {
                    Value::String(s) => s.clone(),
                    other => other.to_string(),
                }));
            }
            let joined = parts.join(" ");
            format!(" {joined} ").contains(" hook ")
                && joined.contains("--agent")
                && joined.contains("wardex")
        }
        _ => false,
    }
}

pub fn menu_state(base: &Path, home: &Path) -> MenuState {
    let paused = is_paused(base);
    MenuState {
        visible: paused || master_enabled(base) || hooks_installed(home),
        paused,
    }
}

fn read_json(path: &Path) -> Option<Value> {
    serde_json::from_slice(&fs::read(path).ok()?).ok()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn pause_and_resume_write_and_remove_the_marker() {
        let dir = tempfile::tempdir().unwrap();
        let base = dir.path().join("base");
        assert!(!is_paused(&base));
        set_paused(false, &base).unwrap();

        set_paused(true, &base).unwrap();
        assert!(is_paused(&base));
        let body: Value = serde_json::from_slice(&fs::read(marker(&base)).unwrap()).unwrap();
        assert_eq!(body["by"], "app");
        assert!(body["paused_at"].as_f64().unwrap() > 1.0e9);
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let mode = fs::metadata(marker(&base)).unwrap().permissions().mode();
            assert_eq!(mode & 0o777, 0o600);
        }
        set_paused(true, &base).unwrap();

        set_paused(false, &base).unwrap();
        assert!(!is_paused(&base));
    }

    #[test]
    fn master_switch_reads_bools_and_words() {
        let dir = tempfile::tempdir().unwrap();
        let file = dir.path().join(SETTINGS_FILE);
        assert!(!master_enabled(dir.path()));
        for (body, expected) in [
            (r#"{"enabled": true}"#, true),
            (r#"{"enabled": "On"}"#, true),
            (r#"{"enabled": "no"}"#, false),
            (r#"{"enabled": 1}"#, false),
            ("{", false),
        ] {
            fs::write(&file, body).unwrap();
            assert_eq!(master_enabled(dir.path()), expected, "{body}");
        }
    }

    #[test]
    fn recognises_wardex_handlers_only() {
        let yes = [
            json!({"type": "http", "url": "http://127.0.0.1:8000/v1/hooks/claude_code/PreToolUse"}),
            json!({"type": "command", "command": "/Users/x/.wardex/hooks/wardex-hook hook PreToolUse --agent claude_code"}),
            json!({"type": "command", "command": "wardex", "args": ["hook", "Stop", "--agent", "codex"]}),
        ];
        let no = [
            json!({"type": "http", "url": "http://example.com/hooks"}),
            json!({"type": "command", "command": "wardex hooks status"}),
            json!({"type": "command", "command": "other hook x --agent y"}),
            json!({"type": "prompt"}),
        ];
        for handler in &yes {
            assert!(is_wardex_handler(handler), "{handler}");
        }
        for handler in &no {
            assert!(!is_wardex_handler(handler), "{handler}");
        }
    }

    #[test]
    fn the_item_shows_when_hooks_are_in_use_or_paused() {
        let dir = tempfile::tempdir().unwrap();
        let home = dir.path().join("home");
        let base = home.join(".wardex");
        fs::create_dir_all(&base).unwrap();
        assert_eq!(menu_state(&base, &home), MenuState { visible: false, paused: false });

        fs::create_dir_all(home.join(".claude")).unwrap();
        fs::write(
            home.join(".claude/settings.json"),
            r#"{"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
                {"type": "command", "command": "wardex hook PreToolUse --agent claude_code"}]}]}}"#,
        )
        .unwrap();
        assert_eq!(menu_state(&base, &home), MenuState { visible: true, paused: false });

        fs::remove_file(home.join(".claude/settings.json")).unwrap();
        set_paused(true, &base).unwrap();
        assert_eq!(menu_state(&base, &home), MenuState { visible: true, paused: true });
    }
}
