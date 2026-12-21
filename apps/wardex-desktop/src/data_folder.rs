//! Moving the data folder (`~/.wardex` or wherever `base-path` points).
//!
//! The server must be stopped first: it keeps logs, caches and settings.json
//! open. Each entry moves with a rename when it stays on the same volume;
//! across volumes it is copied, and the original is deleted only after
//! every copy is complete and the new location is saved. A failure before
//! that point puts everything back.

use std::fmt;
use std::fs;
use std::io;
use std::path::{Path, PathBuf};

use serde_json::Value;


/// macOS writes this into any folder Finder has shown; it does not make a
/// folder "in use".
const FINDER_LITTER: &str = ".DS_Store";

/// `~/.wardex/bin` holds the `wardex` command whatever the data folder is
/// (cli_shim.rs). It never moves out of `~/.wardex`, and it does not make
/// `~/.wardex` unusable as a destination.
const COMMAND_DIR: &str = "bin";

fn command_dir_stays(folder: &Path, home_data: &Path) -> bool {
    resolved(folder) == resolved(home_data)
}

#[derive(Debug, PartialEq)]
pub enum Problem {
    /// The folder chosen is the data folder already.
    Same,
    /// The folder chosen is inside the data folder.
    Inside,
    /// The folder chosen has files in it; the first few names.
    NotEmpty(Vec<String>),
}

impl fmt::Display for Problem {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Problem::Same => write!(f, "same"),
            Problem::Inside => write!(f, "inside"),
            Problem::NotEmpty(names) => write!(f, "{}", names.join(", ")),
        }
    }
}

/// Resolve symlinks in the part of the path that exists, so `/tmp` and
/// `/private/tmp` (or a linked home) compare equal even for a folder that
/// is still to be made.
fn resolved(path: &Path) -> PathBuf {
    let mut rest = Vec::new();
    let mut head = path;
    loop {
        if let Ok(real) = fs::canonicalize(head) {
            return rest.iter().rev().fold(real, |acc, name| acc.join(name));
        }
        match (head.parent(), head.file_name()) {
            (Some(parent), Some(name)) => {
                rest.push(name.to_owned());
                head = parent;
            }
            _ => return path.to_path_buf(),
        }
    }
}

/// Whether `to` can take the data folder now at `from`. `home_data` is
/// `~/.wardex`.
pub fn check(from: &Path, to: &Path, home_data: &Path) -> Result<(), Problem> {
    let (from_r, to_r) = (resolved(from), resolved(to));
    if from_r == to_r {
        return Err(Problem::Same);
    }
    if to_r.starts_with(&from_r) {
        return Err(Problem::Inside);
    }
    let mut names = entries(to);
    if command_dir_stays(to, home_data) {
        names.retain(|name| name != COMMAND_DIR);
    }
    if !names.is_empty() {
        return Err(Problem::NotEmpty(names.into_iter().take(4).collect()));
    }
    Ok(())
}

/// What is in `dir` apart from Finder litter; nothing when it is missing.
fn entries(dir: &Path) -> Vec<String> {
    let Ok(read) = fs::read_dir(dir) else {
        return Vec::new();
    };
    let mut names: Vec<String> = read
        .filter_map(Result::ok)
        .map(|e| e.file_name().to_string_lossy().into_owned())
        .filter(|name| name != FINDER_LITTER)
        .collect();
    names.sort();
    names
}

/// What `move_files` left to finish once the new location is saved.
#[derive(Debug, Default)]
pub struct Moved {
    /// Entries copied across volumes, still in the old folder.
    copied: Vec<PathBuf>,
}

/// Move everything in `from` into `to` (except `~/.wardex/bin`), then
/// rewrite the paths in the moved settings.json. A failure puts back what
/// had moved. Call `finish` once the new location is in use.
pub fn move_files(from: &Path, to: &Path, home_data: &Path) -> io::Result<Moved> {
    if let Some(problem) = check(from, to, home_data).err() {
        return Err(io::Error::new(io::ErrorKind::AlreadyExists, problem.to_string()));
    }
    let _ = fs::remove_file(to.join(FINDER_LITTER));
    fs::create_dir_all(to)?;
    let mut done = Moved::default();
    if !from.exists() {
        return Ok(done);
    }
    let mut renamed: Vec<(PathBuf, PathBuf)> = Vec::new();
    let mut copies: Vec<PathBuf> = Vec::new();
    let outcome = (|| -> io::Result<()> {
        for entry in fs::read_dir(from)? {
            let entry = entry?;
            let name = entry.file_name();
            if name == COMMAND_DIR && command_dir_stays(from, home_data) {
                continue;
            }
            let (src, dst) = (entry.path(), to.join(&name));
            match fs::rename(&src, &dst) {
                Ok(()) => renamed.push((src, dst)),
                Err(err) if is_cross_device(&err) => {
                    copies.push(dst.clone());
                    copy_tree(&src, &dst)?;
                    done.copied.push(src);
                }
                Err(err) => return Err(err),
            }
        }
        relocate_settings(to, from, to)
    })();
    if let Err(err) = outcome {
        for (src, dst) in renamed.iter().rev() {
            let _ = fs::rename(dst, src);
        }
        for copy in &copies {
            let _ = remove_any(copy);
        }
        return Err(err);
    }
    Ok(done)
}

/// Delete what was copied across volumes, then the old folder if nothing
/// else is left in it.
pub fn finish(from: &Path, moved: Moved) -> io::Result<()> {
    for path in &moved.copied {
        remove_any(path)?;
    }
    let _ = fs::remove_file(from.join(FINDER_LITTER));
    // Fails while something kept is still there, such as the `wardex`
    // command; the folder stays for it.
    let _ = fs::remove_dir(from);
    Ok(())
}

fn remove_any(path: &Path) -> io::Result<()> {
    if fs::symlink_metadata(path)?.is_dir() {
        fs::remove_dir_all(path)
    } else {
        fs::remove_file(path)
    }
}

fn is_cross_device(err: &io::Error) -> bool {
    #[cfg(unix)]
    {
        err.raw_os_error() == Some(libc::EXDEV)
    }
    #[cfg(not(unix))]
    {
        // Windows reports ERROR_NOT_SAME_DEVICE (17).
        err.raw_os_error() == Some(17)
    }
}

fn copy_tree(from: &Path, to: &Path) -> io::Result<()> {
    let meta = fs::symlink_metadata(from)?;
    if meta.file_type().is_symlink() {
        let target = fs::read_link(from)?;
        #[cfg(unix)]
        return std::os::unix::fs::symlink(target, to);
        #[cfg(not(unix))]
        return fs::copy(from.parent().unwrap_or(from).join(target), to).map(|_| ());
    }
    if meta.is_dir() {
        fs::create_dir(to)?;
        for entry in fs::read_dir(from)? {
            let entry = entry?;
            copy_tree(&entry.path(), &to.join(entry.file_name()))?;
        }
        fs::set_permissions(to, meta.permissions())
    } else {
        // Copies the permission bits as well.
        fs::copy(from, to).map(|_| ())
    }
}

/// settings.json keeps absolute paths (model folders, the SSD cache, the
/// log folder, tool paths). Every string that is the old folder or lies
/// inside it now points into the new one; anything else stays.
pub fn relocate_settings(base: &Path, from: &Path, to: &Path) -> io::Result<()> {
    let file = crate::paths::settings_file(base);
    let raw = match fs::read(&file) {
        Ok(raw) => raw,
        Err(err) if err.kind() == io::ErrorKind::NotFound => return Ok(()),
        Err(err) => return Err(err),
    };
    let mut root: Value = serde_json::from_slice(&raw)
        .map_err(|err| io::Error::new(io::ErrorKind::InvalidData, err))?;
    let mut froms = vec![from.to_path_buf()];
    let real = resolved(from);
    if real != froms[0] {
        froms.push(real);
    }
    if relocate_value(&mut root, &froms, to) {
        let mut out = serde_json::to_vec_pretty(&root)?;
        out.push(b'\n');
        crate::paths::write_atomic(&file, &out)?;
    }
    Ok(())
}

fn relocate_value(value: &mut Value, froms: &[PathBuf], to: &Path) -> bool {
    match value {
        Value::String(text) => {
            let path = Path::new(text.as_str());
            for from in froms {
                if let Ok(rest) = path.strip_prefix(from) {
                    let moved = if rest.as_os_str().is_empty() {
                        to.to_path_buf()
                    } else {
                        to.join(rest)
                    };
                    *text = moved.to_string_lossy().into_owned();
                    return true;
                }
            }
            false
        }
        Value::Array(items) => items
            .iter_mut()
            .fold(false, |changed, item| relocate_value(item, froms, to) | changed),
        Value::Object(map) => map
            .values_mut()
            .fold(false, |changed, item| relocate_value(item, froms, to) | changed),
        _ => false,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn write(path: &Path, text: &str) {
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(path, text).unwrap();
    }

    #[test]
    fn check_refuses_same_inside_and_full_folders() {
        let dir = tempfile::tempdir().unwrap();
        let base = dir.path().join("base");
        fs::create_dir(&base).unwrap();
        let home_data = dir.path().join(".wardex");
        assert_eq!(check(&base, &base, &home_data), Err(Problem::Same));
        assert_eq!(check(&base, &base.join("models"), &home_data), Err(Problem::Inside));

        let full = dir.path().join("full");
        write(&full.join("b.txt"), "x");
        write(&full.join("a.txt"), "x");
        assert_eq!(
            check(&base, &full, &home_data),
            Err(Problem::NotEmpty(vec!["a.txt".into(), "b.txt".into()]))
        );

        let empty = dir.path().join("empty");
        write(&empty.join(FINDER_LITTER), "");
        assert_eq!(check(&base, &empty, &home_data), Ok(()));
        assert_eq!(check(&base, &dir.path().join("new/deeper"), &home_data), Ok(()));

        // Back to ~/.wardex, where only the `wardex` command is left.
        write(&home_data.join("bin/wardex"), "");
        assert_eq!(check(&base, &home_data, &home_data), Ok(()));
        write(&home_data.join("settings.json"), "{}");
        assert_eq!(
            check(&base, &home_data, &home_data),
            Err(Problem::NotEmpty(vec!["settings.json".into()]))
        );
    }

    #[test]
    fn moves_into_an_empty_folder_and_rewrites_paths_inside_it() {
        let dir = tempfile::tempdir().unwrap();
        let from = dir.path().join("old");
        let to = dir.path().join("picked");
        fs::create_dir(&to).unwrap();
        write(&to.join(FINDER_LITTER), "");
        write(&from.join("models/m/config.json"), "{}");
        let old = from.to_string_lossy().into_owned();
        let settings = json!({
            "server": {"port": 8000, "host": "127.0.0.1"},
            "model": {
                "model_dirs": [format!("{old}/models"), "/Volumes/SSD/models"],
                "model_dir": format!("{old}/models"),
            },
            "cache": {"ssd_cache_dir": format!("{old}/cache")},
            "logging": {"log_dir": old.clone()},
            "mcp": {"config_path": format!("{old}-other/mcp.json")},
        });
        write(&from.join("settings.json"), &settings.to_string());

        let moved = move_files(&from, &to, &dir.path().join(".wardex")).unwrap();
        assert!(moved.copied.is_empty());
        finish(&from, moved).unwrap();
        assert!(!from.exists());
        assert!(to.join("models/m/config.json").is_file());
        let saved: Value =
            serde_json::from_slice(&fs::read(to.join("settings.json")).unwrap()).unwrap();
        let new = to.to_string_lossy().into_owned();
        assert_eq!(
            saved["model"]["model_dirs"],
            json!([format!("{new}/models"), "/Volumes/SSD/models"])
        );
        assert_eq!(saved["model"]["model_dir"], json!(format!("{new}/models")));
        assert_eq!(saved["cache"]["ssd_cache_dir"], json!(format!("{new}/cache")));
        assert_eq!(saved["logging"]["log_dir"], json!(new));
        // A sibling whose name only starts the same is not inside.
        assert_eq!(saved["mcp"]["config_path"], json!(format!("{old}-other/mcp.json")));
        assert_eq!(saved["server"]["port"], json!(8000));
    }

    #[test]
    fn a_missing_folder_becomes_an_empty_one() {
        let dir = tempfile::tempdir().unwrap();
        let to = dir.path().join("a/b");
        move_files(&dir.path().join("never"), &to, &dir.path().join(".wardex")).unwrap();
        assert!(to.is_dir());
    }

    #[test]
    fn refuses_a_full_folder_without_touching_anything() {
        let dir = tempfile::tempdir().unwrap();
        let from = dir.path().join("old");
        let to = dir.path().join("full");
        write(&from.join("settings.json"), "{}");
        write(&to.join("keep.txt"), "mine");
        assert!(move_files(&from, &to, &dir.path().join(".wardex")).is_err());
        assert!(from.join("settings.json").is_file());
        assert_eq!(fs::read_to_string(to.join("keep.txt")).unwrap(), "mine");
    }

    #[test]
    fn kept_names_stay_and_the_old_folder_with_them() {
        let dir = tempfile::tempdir().unwrap();
        let from = dir.path().join(".wardex");
        let to = dir.path().join("data");
        write(&from.join("bin/wardex"), "#!/bin/sh\n");
        write(&from.join("settings.json"), "{}");
        let moved = move_files(&from, &to, &from).unwrap();
        finish(&from, moved).unwrap();
        assert!(from.join("bin/wardex").is_file());
        assert!(!from.join("settings.json").exists());
        assert!(to.join("settings.json").is_file());
        assert!(!to.join("bin").exists());

        // And back again, next to the command that stayed.
        let moved = move_files(&to, &from, &from).unwrap();
        finish(&to, moved).unwrap();
        assert!(from.join("settings.json").is_file());
        assert!(from.join("bin/wardex").is_file());
        assert!(!to.exists());
    }

    #[test]
    fn a_failure_puts_back_what_had_moved() {
        let dir = tempfile::tempdir().unwrap();
        let from = dir.path().join("old");
        let to = dir.path().join("new");
        write(&from.join("models/m.bin"), "w");
        // Not JSON: rewriting the paths fails after the files have moved.
        write(&from.join("settings.json"), "not json");
        assert!(move_files(&from, &to, &dir.path().join(".wardex")).is_err());
        assert!(from.join("models/m.bin").is_file());
        assert!(from.join("settings.json").is_file());
        assert!(entries(&to).is_empty());
    }

    #[test]
    fn copy_tree_keeps_links_and_modes() {
        let dir = tempfile::tempdir().unwrap();
        let from = dir.path().join("old");
        write(&from.join("hooks/wardex-hook"), "#!/bin/sh\n");
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            fs::set_permissions(from.join("hooks/wardex-hook"), fs::Permissions::from_mode(0o700))
                .unwrap();
            std::os::unix::fs::symlink("hooks/wardex-hook", from.join("link")).unwrap();
        }
        let to = dir.path().join("copy");
        copy_tree(&from, &to).unwrap();
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let mode = fs::metadata(to.join("hooks/wardex-hook")).unwrap().permissions().mode();
            assert_eq!(mode & 0o777, 0o700);
            assert_eq!(fs::read_link(to.join("link")).unwrap(), Path::new("hooks/wardex-hook"));
        }
    }
}
