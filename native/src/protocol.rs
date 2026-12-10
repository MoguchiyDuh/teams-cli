use std::io::{self, Write};
use std::sync::{Mutex, OnceLock};

use serde::Deserialize;
use serde_json::{Value, json};

pub const PROTOCOL: u32 = 1;
pub const MAX_LINE: usize = 1024 * 1024;
const MAX_ACTION: usize = 64;

#[derive(Debug, Deserialize)]
pub struct Request {
    #[serde(default)]
    pub v: u32,
    #[serde(default)]
    pub id: Option<u64>,
    #[serde(default)]
    pub action: String,
    #[serde(default)]
    pub params: Value,
}

impl Request {
    pub fn validate(&self) -> Result<(), (&'static str, String)> {
        if self.v != PROTOCOL {
            return Err((
                "protocol",
                format!("unsupported protocol version {}", self.v),
            ));
        }
        if self.action.is_empty() || self.action.len() > MAX_ACTION {
            return Err(("action", "action length is invalid".to_string()));
        }
        if !self
            .action
            .chars()
            .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '-')
        {
            return Err(("action", "action must be lower-case ascii".to_string()));
        }
        if !(self.params.is_null() || self.params.is_object()) {
            return Err(("params", "params must be an object".to_string()));
        }
        Ok(())
    }

    pub fn text(&self, key: &str) -> Option<&str> {
        self.params.get(key).and_then(Value::as_str)
    }

    pub fn required_text(&self, key: &str) -> Result<&str, (&'static str, String)> {
        self.text(key)
            .filter(|v| !v.trim().is_empty())
            .ok_or_else(|| ("params", format!("{key} is required")))
    }

    pub fn flag(&self, key: &str, default: bool) -> bool {
        self.params
            .get(key)
            .and_then(Value::as_bool)
            .unwrap_or(default)
    }

    pub fn count(&self, key: &str, default: usize) -> usize {
        self.params
            .get(key)
            .and_then(Value::as_u64)
            .map(|v| v as usize)
            .unwrap_or(default)
    }
}

fn out() -> &'static Mutex<io::Stdout> {
    static O: OnceLock<Mutex<io::Stdout>> = OnceLock::new();
    return O.get_or_init(|| Mutex::new(io::stdout()));
}

fn write_line(value: &Value) {
    let mut line = value.to_string();
    line.push('\n');
    if let Ok(mut stream) = out().lock() {
        let _ = stream.write_all(line.as_bytes());
        let _ = stream.flush();
    }
}

fn envelope(id: Option<u64>) -> Value {
    let mut value = json!({"v": PROTOCOL});
    if let Some(number) = id {
        value["id"] = json!(number);
    }
    return value;
}

pub fn reply(id: Option<u64>, data: Value) {
    let mut value = envelope(id);
    value["ok"] = json!(true);
    value["data"] = data;
    write_line(&value);
}

pub fn fail(id: Option<u64>, code: &str, message: &str) {
    if id.is_none() {
        event("error", json!({"code": code, "message": message}));
        return;
    }
    let mut value = envelope(id);
    value["ok"] = json!(false);
    value["error"] = json!({"code": code, "message": message});
    write_line(&value);
}

pub fn event(name: &str, data: Value) {
    let mut value = envelope(None);
    value["event"] = json!(name);
    value["data"] = data;
    write_line(&value);
}

#[cfg(test)]
mod tests {
    use super::*;

    fn parse(raw: &str) -> Request {
        serde_json::from_str(raw).expect("request parses")
    }

    #[test]
    fn accepts_minimal_request() {
        let request = parse(r#"{"v":1,"id":7,"action":"ping"}"#);
        assert!(request.validate().is_ok());
        assert_eq!(request.id, Some(7));
        assert!(request.params.is_null());
    }

    #[test]
    fn rejects_wrong_protocol() {
        let request = parse(r#"{"v":2,"action":"ping"}"#);
        assert_eq!(request.validate().unwrap_err().0, "protocol");
    }

    #[test]
    fn rejects_bad_actions() {
        for raw in [
            r#"{"v":1,"action":""}"#,
            r#"{"v":1,"action":"Ping"}"#,
            r#"{"v":1,"action":"pi ng"}"#,
            r#"{"v":1,"action":"../../etc"}"#,
        ] {
            assert!(parse(raw).validate().is_err(), "{raw} accepted");
        }
        let long = format!(r#"{{"v":1,"action":"{}"}}"#, "a".repeat(65));
        assert!(parse(&long).validate().is_err());
    }

    #[test]
    fn rejects_non_object_params() {
        let request = parse(r#"{"v":1,"action":"ping","params":[1,2]}"#);
        assert_eq!(request.validate().unwrap_err().0, "params");
    }

    #[test]
    fn reads_typed_params() {
        let request =
            parse(r#"{"v":1,"action":"mute","params":{"value":false,"count":3,"text":"x"}}"#);
        assert_eq!(request.flag("value", true), false);
        assert_eq!(request.count("count", 0), 3);
        assert_eq!(request.required_text("text"), Ok("x"));
        assert!(request.required_text("missing").is_err());
        assert_eq!(
            request.required_text("blank"),
            Err(("params", "blank is required".to_string()))
        );
    }
}
