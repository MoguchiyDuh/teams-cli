use std::io::BufRead;
use std::sync::mpsc::Sender;

use crate::protocol::{self, Request};
use crate::ui::{self, AppEvent};

pub fn run(command_source: impl BufRead) {
    let (event_tx, _event_rx) = std::sync::mpsc::channel::<AppEvent>();
    protocol::event(
        "hello",
        serde_json::json!({"protocol": protocol::PROTOCOL, "ui": false}),
    );
    let mut input = command_source;
    loop {
        let mut line: Vec<u8> = Vec::new();
        match input.read_until(b'\n', &mut line) {
            Ok(0) => {
                protocol::event("ended", serde_json::json!({"reason": "input_closed"}));
                return;
            }
            Ok(_) => {}
            Err(error) => {
                protocol::fail(None, "io", &format!("stdin: {error}"));
                std::process::exit(1);
            }
        }
        while line.last() == Some(&b'\n') || line.last() == Some(&b'\r') {
            line.pop();
        }
        if line.is_empty() {
            continue;
        }
        if line.len() > protocol::MAX_LINE {
            protocol::fail(None, "limit", "request exceeds the 1 MiB line limit");
            continue;
        }
        dispatch(&event_tx, &line);
    }
}

fn dispatch(sender: &Sender<AppEvent>, line: &[u8]) {
    let request: Request = match serde_json::from_slice(line) {
        Ok(value) => value,
        Err(error) => {
            protocol::fail(None, "arg", &error.to_string());
            return;
        }
    };
    if let Err((code, message)) = request.validate() {
        protocol::fail(request.id, code, &message);
        return;
    }
    ui::dispatch(None, sender, request);
}
