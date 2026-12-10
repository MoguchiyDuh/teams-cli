use std::sync::{Mutex, OnceLock};

use ost::api::client::TeamsClient;
use ost::api::{read_messages_data, send_message_with_client};
use serde_json::{Value, json};

fn runtime() -> Result<&'static tokio::runtime::Runtime, String> {
    static RUNTIME: OnceLock<tokio::runtime::Runtime> = OnceLock::new();
    if let Some(existing) = RUNTIME.get() {
        return Ok(existing);
    }
    let built = tokio::runtime::Runtime::new().map_err(|error| format!("runtime: {error}"))?;
    let _ = RUNTIME.set(built);
    return RUNTIME
        .get()
        .ok_or_else(|| "runtime: init lost".to_string());
}

fn client_slot() -> &'static Mutex<Option<TeamsClient>> {
    static CLIENT: OnceLock<Mutex<Option<TeamsClient>>> = OnceLock::new();
    return CLIENT.get_or_init(|| Mutex::new(None));
}

fn with_client<T>(body: impl FnOnce(&TeamsClient) -> Result<T, String>) -> Result<T, String> {
    let runtime = runtime()?;
    let mut slot = client_slot()
        .lock()
        .map_err(|_| "chat client lock poisoned".to_string())?;
    if slot.is_none() {
        let built = runtime
            .block_on(TeamsClient::new())
            .map_err(|error| format!("chat client: {error:#}"))?;
        *slot = Some(built);
    }
    let client = slot
        .as_ref()
        .ok_or_else(|| "chat client missing".to_string())?;
    return body(client);
}

fn render(content: &str) -> String {
    return content.replace("\r\n", "\n").trim().to_string();
}

pub fn read(thread: &str, limit: usize) -> Result<Value, String> {
    let limit = limit.clamp(1, 200);
    let runtime = runtime()?;
    let messages = with_client(|client| {
        return runtime
            .block_on(read_messages_data(client, thread, limit))
            .map_err(|error| format!("chat read: {error:#}"));
    })?;
    let rows: Vec<Value> = messages
        .iter()
        .filter_map(|message| {
            let text = render(&message.content);
            if text.is_empty() {
                return None;
            }
            return Some(json!({
                "id": message.id,
                "sender": message.sender,
                "timestamp": message.timestamp,
                "text": text,
            }));
        })
        .collect();
    return Ok(json!({"thread": thread, "messages": rows}));
}

pub fn send(thread: &str, text: &str) -> Result<Value, String> {
    let body = text.trim();
    if body.is_empty() {
        return Err("chat message is empty".to_string());
    }
    if body.len() > 32 * 1024 {
        return Err("chat message is too large".to_string());
    }
    let runtime = runtime()?;
    with_client(|client| {
        return runtime
            .block_on(send_message_with_client(client, thread, body))
            .map_err(|error| format!("chat send: {error:#}"));
    })?;
    return Ok(json!({"thread": thread, "sent": true}));
}
