mod chat;
mod headless;
mod protocol;
mod ui;

use std::io::{self, BufRead};
use std::process::ExitCode;
use std::sync::Mutex;
use std::sync::OnceLock;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{Receiver, Sender, sync_channel};

use ost::calling::camera::CameraCapture;
use ost::calling::codec::H264Encoder;

pub static CAMERA_ENABLED: AtomicBool = AtomicBool::new(true);
static CAMERA_STARTED: AtomicBool = AtomicBool::new(false);

pub struct PreviewFrame {
    pub width: u32,
    pub height: u32,
    pub data: Vec<u8>,
}

pub static PREVIEW: OnceLock<Mutex<Receiver<PreviewFrame>>> = OnceLock::new();

fn start_camera() {
    if CAMERA_STARTED.swap(true, Ordering::Relaxed) {
        return;
    }
    let (preview_tx, preview_rx) = sync_channel::<PreviewFrame>(2);
    let _ = PREVIEW.set(Mutex::new(preview_rx));
    let preview_tx = preview_tx.clone();
    std::thread::spawn(move || {
        let (capture, frames) = match CameraCapture::start(None, 320, 240, 15) {
            Ok(value) => value,
            Err(error) => {
                protocol::event(
                    "error",
                    serde_json::json!({"message": format!("camera: {error}")}),
                );
                return;
            }
        };
        let mut encoder = match H264Encoder::new(320, 240, 15.0, 700) {
            Ok(value) => value,
            Err(error) => {
                protocol::event(
                    "error",
                    serde_json::json!({"message": format!("camera encoder: {error}")}),
                );
                return;
            }
        };
        let _capture = capture;
        while let Ok(frame) = frames.recv() {
            let _ = preview_tx.try_send(PreviewFrame {
                width: frame.width,
                height: frame.height,
                data: frame.data.clone(),
            });
            if !CAMERA_ENABLED.load(Ordering::Relaxed) {
                continue;
            }
            let nals = match encoder.encode(&frame.data) {
                Ok(value) => value,
                Err(error) => {
                    protocol::event(
                        "error",
                        serde_json::json!({"message": format!("camera encode: {error}")}),
                    );
                    continue;
                }
            };
            if nals.is_empty() {
                continue;
            }
            let payload = ostmac_core::live::frame_nals(&nals);
            let _ = ostmac_core::live::video_send_push_bytes_json(&payload);
        }
        return;
    });
}

fn read_commands(sender: Sender<Vec<u8>>) {
    let stdin = io::stdin();
    let mut input = stdin.lock();
    loop {
        let mut line: Vec<u8> = Vec::new();
        match input.read_until(b'\n', &mut line) {
            Ok(0) => {
                protocol::event("ended", serde_json::json!({"reason": "input_closed"}));
                std::process::exit(0);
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
        if sender.send(line).is_err() {
            return;
        }
    }
}

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let action = args.first().cloned().unwrap_or_else(|| "serve".to_string());
    let headless = args.iter().any(|value| value == "--headless")
        || std::env::var_os("TEAMS_CALL_HEADLESS").is_some();
    match action.as_str() {
        "self-test" => {
            println!("{}", ostmac_core::av::call_dry_run_json());
            return ExitCode::SUCCESS;
        }
        "serve" | "join" => {}
        other => {
            eprintln!("unknown action: {other}");
            return ExitCode::FAILURE;
        }
    }
    if headless {
        headless::run(io::stdin().lock());
        return ExitCode::SUCCESS;
    }

    let (command_tx, command_rx) = std::sync::mpsc::channel::<Vec<u8>>();
    std::thread::spawn(move || read_commands(command_tx));
    let (event_tx, event_rx) = std::sync::mpsc::channel();

    ui::run(command_rx, event_rx, event_tx);
    return ExitCode::SUCCESS;
}
