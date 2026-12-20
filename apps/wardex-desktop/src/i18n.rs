//! English and Vietnamese strings for the tray, the dialogs and the shell's
//! own pages. The tables are the JSON files under `ui/i18n`, so the pages
//! and the native parts read the same text.

use std::collections::BTreeMap;
use std::sync::OnceLock;

use crate::config::SUPPORTED_LANGUAGES;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Lang {
    En,
    Vi,
}

pub type Table = BTreeMap<String, String>;

const EN_JSON: &str = include_str!("../ui/i18n/en.json");
const VI_JSON: &str = include_str!("../ui/i18n/vi.json");

impl Lang {
    pub fn code(self) -> &'static str {
        match self {
            Lang::En => "en",
            Lang::Vi => "vi",
        }
    }

    fn from_code(code: &str) -> Option<Self> {
        // "vi", "vi-VN" and "vi_VN.UTF-8" all mean Vietnamese.
        let primary = code
            .split(['-', '_', '.'])
            .next()
            .unwrap_or("")
            .to_ascii_lowercase();
        match primary.as_str() {
            "en" => Some(Lang::En),
            "vi" => Some(Lang::Vi),
            _ => None,
        }
    }

    /// The dashboard's language setting wins; without one, follow the
    /// system. Anything else is English.
    pub fn resolve(setting: Option<&str>, system: Option<&str>) -> Self {
        setting
            .filter(|code| SUPPORTED_LANGUAGES.contains(code))
            .and_then(Self::from_code)
            .or_else(|| system.and_then(Self::from_code))
            .unwrap_or(Lang::En)
    }

    pub fn table(self) -> &'static Table {
        static EN: OnceLock<Table> = OnceLock::new();
        static VI: OnceLock<Table> = OnceLock::new();
        let (cell, json) = match self {
            Lang::En => (&EN, EN_JSON),
            Lang::Vi => (&VI, VI_JSON),
        };
        cell.get_or_init(|| serde_json::from_str(json).expect("ui/i18n JSON is a flat string map"))
    }

    /// The text for `key`; English when the language lacks it, and the key
    /// itself when English lacks it too.
    pub fn t(self, key: &str) -> &'static str {
        self.table()
            .get(key)
            .or_else(|| Lang::En.table().get(key))
            .map(String::as_str)
            .unwrap_or_else(|| Box::leak(key.to_owned().into_boxed_str()))
    }

    /// `t` with `{name}` placeholders filled in.
    pub fn tf(self, key: &str, params: &[(&str, &str)]) -> String {
        let mut text = self.t(key).to_owned();
        for (name, value) in params {
            text = text.replace(&format!("{{{name}}}"), value);
        }
        text
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn placeholders(text: &str) -> Vec<String> {
        let mut found: Vec<String> = text
            .split('{')
            .skip(1)
            .filter_map(|rest| rest.split_once('}').map(|(name, _)| name.to_owned()))
            .collect();
        found.sort();
        found
    }

    #[test]
    fn both_languages_have_the_same_keys_and_placeholders() {
        let en = Lang::En.table();
        let vi = Lang::Vi.table();
        assert_eq!(
            en.keys().collect::<Vec<_>>(),
            vi.keys().collect::<Vec<_>>()
        );
        for (key, text) in en {
            assert!(!text.trim().is_empty(), "{key} is empty");
            assert!(!vi[key].trim().is_empty(), "{key} is empty in vi");
            assert_eq!(placeholders(text), placeholders(&vi[key]), "{key}");
        }
    }

    #[test]
    fn resolve_prefers_the_setting_then_the_system() {
        assert_eq!(Lang::resolve(Some("vi"), Some("en-US")), Lang::Vi);
        assert_eq!(Lang::resolve(Some("en"), Some("vi-VN")), Lang::En);
        assert_eq!(Lang::resolve(None, Some("vi_VN.UTF-8")), Lang::Vi);
        // A language that is no longer shipped falls through to the system.
        assert_eq!(Lang::resolve(Some("ko"), Some("vi-VN")), Lang::Vi);
        assert_eq!(Lang::resolve(Some("ko"), Some("ja-JP")), Lang::En);
        assert_eq!(Lang::resolve(None, None), Lang::En);
    }

    #[test]
    fn fills_placeholders_and_falls_back_to_the_key() {
        assert_eq!(
            Lang::En.tf("tray.status.running", &[("port", "8000")]),
            "Server: running (port 8000)"
        );
        assert_eq!(
            Lang::Vi.tf("tray.status.running", &[("port", "8000")]),
            "Server: đang chạy (cổng 8000)"
        );
        assert_eq!(Lang::Vi.t("no.such.key"), "no.such.key");
    }
}
