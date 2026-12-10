use std::cell::RefCell;
use std::collections::HashMap;
use std::rc::Rc;
use std::sync::atomic::Ordering;
use std::sync::mpsc::{Receiver, Sender};
use std::time::Duration;

use gtk::glib;
use gtk::prelude::*;
use ost::calling::codec::H264Decoder;
use serde_json::{Value, json};

use crate::protocol::{self, Request};
use crate::{CAMERA_ENABLED, PREVIEW, PreviewFrame};

const SELF_TILE: u32 = u32::MAX;

pub enum AppEvent {
    Joined { ok: bool, detail: String },
    Ended { reason: String },
}

struct Tile {
    picture: gtk::Picture,
    label: gtk::Label,
    container: gtk::Box,
    decoder: H264Decoder,
}

pub struct Ui {
    window: gtk::ApplicationWindow,
    status: gtk::Label,
    grid: gtk::Grid,
    roster: gtk::ListBox,
    lobby: gtk::ListBox,
    lobby_panel: gtk::Box,
    chat_view: gtk::TextView,
    chat_panel: gtk::Box,
    mute_button: gtk::ToggleButton,
    camera_button: gtk::ToggleButton,
    end_button: gtk::Button,
    tiles: HashMap<u32, Tile>,
    order: Vec<u32>,
    muted: bool,
    camera: bool,
    joined: bool,
    thread: String,
    roster_signature: String,
    lobby_signature: String,
    chat_signature: String,
}

fn i420_to_rgba(data: &[u8], width: u32, height: u32) -> Vec<u8> {
    let w = width as usize;
    let h = height as usize;
    if w == 0 || h == 0 {
        return Vec::new();
    }
    let y_size = w * h;
    let uv = (w / 2) * (h / 2);
    if data.len() < y_size + uv * 2 {
        return Vec::new();
    }
    let (y, rest) = data.split_at(y_size);
    let (u, v) = rest.split_at(uv);
    let mut out = vec![255u8; w * h * 4];
    for row in 0..h {
        for col in 0..w {
            let luma = (y[row * w + col] as i32 - 16).max(0);
            let cb = u[(row / 2) * (w / 2) + col / 2] as i32 - 128;
            let cr = v[(row / 2) * (w / 2) + col / 2] as i32 - 128;
            let index = (row * w + col) * 4;
            out[index] = ((298 * luma + 409 * cr + 128) >> 8).clamp(0, 255) as u8;
            out[index + 1] = ((298 * luma - 100 * cb - 208 * cr + 128) >> 8).clamp(0, 255) as u8;
            out[index + 2] = ((298 * luma + 516 * cb + 128) >> 8).clamp(0, 255) as u8;
        }
    }
    return out;
}

fn paint(picture: &gtk::Picture, width: u32, height: u32, rgba: &[u8]) {
    let texture = gtk::gdk::MemoryTexture::new(
        width as i32,
        height as i32,
        gtk::gdk::MemoryFormat::R8g8b8a8,
        &glib::Bytes::from_owned(rgba.to_vec()),
        (width * 4) as usize,
    );
    picture.set_paintable(Some(&texture));
}

fn parse(raw: &str) -> Value {
    return serde_json::from_str(raw).unwrap_or(Value::Null);
}

fn participant_line(value: &Value) -> String {
    let name = value.get("name").and_then(Value::as_str).unwrap_or("?");
    let mut marks: Vec<&str> = Vec::new();
    if value
        .get("is_self")
        .and_then(Value::as_bool)
        .unwrap_or(false)
    {
        marks.push("you");
    }
    match value.get("muted").and_then(Value::as_bool) {
        Some(true) => marks.push("muted"),
        Some(false) => marks.push("live"),
        None => {}
    }
    if value
        .get("video_on")
        .and_then(Value::as_bool)
        .unwrap_or(false)
    {
        marks.push("camera");
    }
    if value
        .get("screen_on")
        .and_then(Value::as_bool)
        .unwrap_or(false)
    {
        marks.push("sharing");
    }
    if marks.is_empty() {
        return name.to_string();
    }
    return format!("{name}  ({})", marks.join(", "));
}

fn list_clear(list: &gtk::ListBox) {
    while let Some(child) = list.first_child() {
        list.remove(&child);
    }
}

fn arrange(ui: &mut Ui) {
    while let Some(child) = ui.grid.first_child() {
        ui.grid.remove(&child);
    }
    let mut index = 0usize;
    let keys: Vec<u32> = ui
        .order
        .iter()
        .copied()
        .chain(std::iter::once(SELF_TILE))
        .collect();
    for key in keys {
        let Some(tile) = ui.tiles.get(&key) else {
            continue;
        };
        let column = (index % 3) as i32;
        let row = (index / 3) as i32;
        ui.grid.attach(&tile.container, column, row, 1, 1);
        index += 1;
    }
}

impl Ui {
    fn ensure_tile(ui: &mut Ui, key: u32, caption: &str) -> bool {
        if ui.tiles.contains_key(&key) {
            return true;
        }
        let Ok(decoder) = H264Decoder::new() else {
            protocol::event("error", json!({"message": "h264 decoder unavailable"}));
            return false;
        };
        let picture = gtk::Picture::new();
        picture.set_can_shrink(true);
        picture.set_content_fit(gtk::ContentFit::Contain);
        picture.set_size_request(320, 180);
        picture.set_hexpand(true);
        picture.set_vexpand(true);
        let label = gtk::Label::new(Some(caption));
        label.set_xalign(0.0);
        label.set_ellipsize(gtk::pango::EllipsizeMode::End);
        let container = gtk::Box::new(gtk::Orientation::Vertical, 2);
        container.append(&picture);
        container.append(&label);
        ui.tiles.insert(
            key,
            Tile {
                picture,
                label,
                container,
                decoder,
            },
        );
        return true;
    }

    fn refresh_roster(&mut self) {
        let roster = parse(&ostmac_core::calls::call_roster_json());
        let participants = roster
            .get("participants")
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default();
        let lobby = roster
            .get("lobby")
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default();
        let dominant = roster
            .get("dominant_id")
            .and_then(Value::as_str)
            .unwrap_or("");
        if let Some(log) = roster.get("log").and_then(Value::as_array) {
            for line in log {
                if let Some(text) = line.as_str() {
                    protocol::event("log", json!({"message": text}));
                }
            }
        }

        let signature = participants
            .iter()
            .map(participant_line)
            .collect::<Vec<_>>()
            .join("\n");
        if signature != self.roster_signature {
            self.roster_signature = signature;
            list_clear(&self.roster);
            for participant in &participants {
                let row = gtk::ListBoxRow::new();
                let line = participant_line(participant);
                let is_dominant = participant.get("id").and_then(Value::as_str) == Some(dominant);
                let label = gtk::Label::new(None);
                if is_dominant {
                    label.set_markup(&format!("<b>{}</b>", glib::markup_escape_text(&line)));
                } else {
                    label.set_text(&line);
                }
                label.set_xalign(0.0);
                label.set_ellipsize(gtk::pango::EllipsizeMode::End);
                row.set_child(Some(&label));
                self.roster.append(&row);
            }
            protocol::event(
                "roster",
                json!({"participants": participants, "dominant": dominant}),
            );
        }

        let lobby_signature = lobby
            .iter()
            .map(|entry| {
                entry
                    .get("id")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_string()
            })
            .collect::<Vec<_>>()
            .join(",");
        if lobby_signature != self.lobby_signature {
            self.lobby_signature = lobby_signature;
            list_clear(&self.lobby);
            self.lobby_panel.set_visible(!lobby.is_empty());
            for entry in &lobby {
                let row = gtk::ListBoxRow::new();
                let line = gtk::Box::new(gtk::Orientation::Horizontal, 6);
                let name = entry
                    .get("name")
                    .and_then(Value::as_str)
                    .unwrap_or("?")
                    .to_string();
                let mri = entry
                    .get("id")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_string();
                let label = gtk::Label::new(Some(&name));
                label.set_xalign(0.0);
                label.set_hexpand(true);
                line.append(&label);
                let admit = gtk::Button::with_label("Admit");
                let deny = gtk::Button::with_label("Deny");
                let (mri_a, name_a) = (mri.clone(), name.clone());
                admit.connect_clicked(move |_| {
                    let (mri, name) = (mri_a.clone(), name_a.clone());
                    std::thread::spawn(move || {
                        let raw = ostmac_core::calls::call_lobby_admit_json(&mri, &name);
                        let data = parse(&raw);
                        if data.get("ok").and_then(Value::as_bool) != Some(true) {
                            protocol::event(
                                "error",
                                json!({"message": "admit failed", "response": data}),
                            );
                        }
                    });
                });
                let (mri_d, name_d) = (mri.clone(), name.clone());
                deny.connect_clicked(move |_| {
                    let (mri, name) = (mri_d.clone(), name_d.clone());
                    std::thread::spawn(move || {
                        let raw = ostmac_core::calls::call_lobby_deny_json(&mri, &name);
                        let data = parse(&raw);
                        if data.get("ok").and_then(Value::as_bool) != Some(true) {
                            protocol::event(
                                "error",
                                json!({"message": "deny failed", "response": data}),
                            );
                        }
                    });
                });
                line.append(&admit);
                line.append(&deny);
                row.set_child(Some(&line));
                self.lobby.append(&row);
            }
            let admit_all = gtk::Button::with_label("Admit all");
            admit_all.connect_clicked(|_| {
                std::thread::spawn(|| {
                    let raw = ostmac_core::calls::call_lobby_admit_all_json();
                    let data = parse(&raw);
                    if data.get("ok").and_then(Value::as_bool) != Some(true) {
                        protocol::event(
                            "error",
                            json!({"message": "admit all failed", "response": data}),
                        );
                    }
                });
            });
            let row = gtk::ListBoxRow::new();
            row.set_child(Some(&admit_all));
            self.lobby.append(&row);
            protocol::event("lobby", json!({"participants": lobby}));
        }

        self.end_button.set_visible(false);
    }

    fn update_tiles(&mut self) {
        let roster = parse(&ostmac_core::calls::call_roster_json());
        let participants = roster
            .get("participants")
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default();
        let dominant = roster
            .get("dominant_id")
            .and_then(Value::as_str)
            .unwrap_or("");
        let mut wanted: Vec<u32> = Vec::new();
        let mut labels: HashMap<u32, String> = HashMap::new();
        for participant in &participants {
            let name = participant
                .get("name")
                .and_then(Value::as_str)
                .unwrap_or("?")
                .to_string();
            if participant
                .get("screen_on")
                .and_then(Value::as_bool)
                .unwrap_or(false)
                && let Some(msi) = participant.get("screen_msi").and_then(Value::as_u64)
            {
                let key = msi as u32;
                if !wanted.contains(&key) {
                    wanted.push(key);
                    labels.insert(key, format!("{name} (screen)"));
                }
            }
            if participant
                .get("video_on")
                .and_then(Value::as_bool)
                .unwrap_or(false)
                && let Some(msi) = participant.get("video_msi").and_then(Value::as_u64)
            {
                let key = msi as u32;
                if !wanted.contains(&key) {
                    wanted.push(key);
                    labels.insert(key, name.clone());
                }
            }
        }
        if let Some(entry) = participants
            .iter()
            .find(|p| p.get("id").and_then(Value::as_str) == Some(dominant))
            && let Some(msi) = entry.get("video_msi").and_then(Value::as_u64)
        {
            let key = msi as u32;
            if let Some(index) = wanted.iter().position(|value| *value == key) {
                let value = wanted.remove(index);
                wanted.insert(0, value);
            }
        }
        wanted.truncate(9);

        let mut changed = wanted != self.order;
        for key in &wanted {
            if !self.tiles.contains_key(key) {
                let caption = labels.get(key).map(String::as_str).unwrap_or("");
                if Ui::ensure_tile(self, *key, caption) {
                    changed = true;
                }
            } else if let Some(tile) = self.tiles.get(key)
                && let Some(caption) = labels.get(key)
                && tile.label.text().as_str() != caption.as_str()
            {
                tile.label.set_text(caption);
            }
        }
        if changed {
            self.order = wanted;
            self.tiles
                .retain(|key, _| *key == SELF_TILE || self.order.contains(key));
            arrange(self);
        }

        let keys = self.order.clone();
        for key in keys {
            let (payload, _, present) = ostmac_core::live::video_source_poll_raw(key);
            if !present || payload.is_empty() {
                continue;
            }
            let Some(tile) = self.tiles.get_mut(&key) else {
                continue;
            };
            let Ok(nals) = ostmac_core::live::unframe_nals(&payload) else {
                continue;
            };
            for nal in nals {
                match tile.decoder.decode(&nal) {
                    Ok(Some(frame)) => {
                        let rgba = i420_to_rgba(&frame.data, frame.width, frame.height);
                        if !rgba.is_empty() {
                            paint(&tile.picture, frame.width, frame.height, &rgba);
                        }
                    }
                    Ok(None) => {}
                    Err(error) => {
                        protocol::event("error", json!({"message": format!("decode: {error}")}));
                    }
                }
            }
        }
        if !self.order.is_empty() {
            ostmac_core::live::video_subscribe_json(&self.order);
        }
    }

    fn update_preview(&mut self) {
        if !self.camera {
            if let Some(tile) = self.tiles.get(&SELF_TILE) {
                tile.container.set_visible(false);
            }
            return;
        }
        let Some(receiver) = PREVIEW.get() else {
            return;
        };
        let Ok(receiver) = receiver.lock() else {
            return;
        };
        let mut latest: Option<PreviewFrame> = None;
        while let Ok(frame) = receiver.try_recv() {
            latest = Some(frame);
        }
        if latest.is_none() {
            return;
        }
        let frame = latest.expect("preview frame");
        let rgba = i420_to_rgba(&frame.data, frame.width, frame.height);
        if rgba.is_empty() {
            return;
        }
        let inserted = !self.tiles.contains_key(&SELF_TILE);
        if inserted && !Ui::ensure_tile(self, SELF_TILE, "You") {
            return;
        }
        if let Some(tile) = self.tiles.get(&SELF_TILE) {
            tile.container.set_visible(true);
            paint(&tile.picture, frame.width, frame.height, &rgba);
        }
        if inserted {
            arrange(self);
        }
    }

    fn append_chat(&mut self, messages: &[Value]) {
        let mut lines: Vec<String> = Vec::new();
        for message in messages {
            let sender = message.get("sender").and_then(Value::as_str).unwrap_or("?");
            let stamp = message
                .get("timestamp")
                .and_then(Value::as_str)
                .unwrap_or("");
            let text = message.get("text").and_then(Value::as_str).unwrap_or("");
            let short = stamp.get(11..16).unwrap_or("");
            let line = if short.is_empty() {
                format!("{sender}: {text}")
            } else {
                format!("[{short}] {sender}: {text}")
            };
            lines.push(line);
        }
        let joined = lines.join("\n");
        if joined == self.chat_signature {
            return;
        }
        self.chat_signature = joined.clone();
        let buffer = self.chat_view.buffer();
        buffer.set_text(&joined);
        let mut end = buffer.end_iter();
        self.chat_view
            .scroll_to_iter(&mut end, 0.0, false, 0.0, 1.0);
    }
}

fn build_window(application: &gtk::Application, sender: Sender<AppEvent>) -> Rc<RefCell<Ui>> {
    let window = gtk::ApplicationWindow::builder()
        .application(application)
        .title("Teams meeting")
        .default_width(1180)
        .default_height(760)
        .build();

    let header = gtk::HeaderBar::new();
    let status = gtk::Label::new(Some("idle"));
    status.set_hexpand(true);
    status.set_xalign(0.0);
    status.set_ellipsize(gtk::pango::EllipsizeMode::End);
    header.set_title_widget(Some(&status));
    window.set_titlebar(Some(&header));

    let root = gtk::Box::new(gtk::Orientation::Vertical, 0);
    let paned = gtk::Paned::new(gtk::Orientation::Horizontal);
    paned.set_wide_handle(true);
    paned.set_position(760);
    paned.set_vexpand(true);

    let grid = gtk::Grid::new();
    grid.set_row_spacing(6);
    grid.set_column_spacing(6);
    grid.set_hexpand(true);
    grid.set_vexpand(true);
    let stage = gtk::ScrolledWindow::builder()
        .child(&grid)
        .vexpand(true)
        .build();
    paned.set_start_child(Some(&stage));

    let sidebar = gtk::Box::new(gtk::Orientation::Vertical, 6);
    sidebar.set_size_request(320, -1);
    let roster_label = gtk::Label::new(Some("Participants"));
    roster_label.set_xalign(0.0);
    sidebar.append(&roster_label);
    let roster = gtk::ListBox::new();
    roster.set_selection_mode(gtk::SelectionMode::None);
    let roster_scroll = gtk::ScrolledWindow::builder()
        .child(&roster)
        .vexpand(true)
        .min_content_height(150)
        .build();
    sidebar.append(&roster_scroll);

    let lobby_panel = gtk::Box::new(gtk::Orientation::Vertical, 4);
    let lobby_label = gtk::Label::new(Some("Waiting in lobby"));
    lobby_label.set_xalign(0.0);
    lobby_panel.append(&lobby_label);
    let lobby = gtk::ListBox::new();
    lobby.set_selection_mode(gtk::SelectionMode::None);
    lobby_panel.append(&lobby);
    lobby_panel.set_visible(false);
    sidebar.append(&lobby_panel);

    let chat_panel = gtk::Box::new(gtk::Orientation::Vertical, 4);
    let chat_view = gtk::TextView::new();
    chat_view.set_editable(false);
    chat_view.set_cursor_visible(false);
    chat_view.set_wrap_mode(gtk::WrapMode::WordChar);
    let chat_scroll = gtk::ScrolledWindow::builder()
        .child(&chat_view)
        .vexpand(true)
        .min_content_height(200)
        .build();
    chat_panel.append(&chat_scroll);
    let chat_entry = gtk::Entry::new();
    chat_entry.set_placeholder_text(Some("Message the meeting"));
    chat_panel.append(&chat_entry);
    sidebar.append(&chat_panel);
    paned.set_end_child(Some(&sidebar));
    root.append(&paned);

    let controls = gtk::Box::new(gtk::Orientation::Horizontal, 6);
    controls.set_margin_top(6);
    controls.set_margin_bottom(6);
    controls.set_margin_start(6);
    controls.set_margin_end(6);
    let chat_button = gtk::ToggleButton::with_label("Chat");
    chat_button.set_active(true);
    controls.append(&chat_button);
    let mute_button = gtk::ToggleButton::with_label("Mute");
    mute_button.set_sensitive(false);
    controls.append(&mute_button);
    let camera_button = gtk::ToggleButton::with_label("Camera");
    camera_button.set_sensitive(false);
    controls.append(&camera_button);
    let share_button = gtk::Button::with_label("Share screen");
    share_button.set_sensitive(false);
    share_button.set_tooltip_text(Some(
        "Outgoing screen sharing needs the Teams VBSS send negotiation, which this client does not offer",
    ));
    controls.append(&share_button);
    let spacer = gtk::Box::new(gtk::Orientation::Horizontal, 0);
    spacer.set_hexpand(true);
    controls.append(&spacer);
    let end_button = gtk::Button::with_label("End meeting");
    end_button.set_visible(false);
    controls.append(&end_button);
    let leave_button = gtk::Button::with_label("Leave");
    controls.append(&leave_button);
    root.append(&controls);
    window.set_child(Some(&root));

    let ui = Rc::new(RefCell::new(Ui {
        window: window.clone(),
        status,
        grid,
        roster,
        lobby,
        lobby_panel,
        chat_view,
        chat_panel,
        mute_button: mute_button.clone(),
        camera_button: camera_button.clone(),
        end_button: end_button.clone(),
        tiles: HashMap::new(),
        order: Vec::new(),
        muted: false,
        camera: false,
        joined: false,
        thread: String::new(),
        roster_signature: String::new(),
        lobby_signature: String::new(),
        chat_signature: String::new(),
    }));

    let weak = Rc::downgrade(&ui);
    mute_button.connect_toggled(move |button| {
        let Some(ui) = weak.upgrade() else { return };
        let muted = button.is_active();
        let mut state = ui.borrow_mut();
        if state.muted == muted {
            return;
        }
        state.muted = muted;
        button.set_label(if muted { "Unmute" } else { "Mute" });
        drop(state);
        std::thread::spawn(move || {
            let raw = ostmac_core::live::call_mute_json(muted);
            protocol::event("mute", parse(&raw));
        });
    });

    let weak = Rc::downgrade(&ui);
    camera_button.connect_toggled(move |button| {
        let Some(ui) = weak.upgrade() else { return };
        let enabled = button.is_active();
        let mut state = ui.borrow_mut();
        if state.camera == enabled {
            return;
        }
        state.camera = enabled;
        CAMERA_ENABLED.store(enabled, Ordering::Relaxed);
        if let Some(tile) = state.tiles.get(&SELF_TILE) {
            tile.container.set_visible(enabled);
        }
        drop(state);
        protocol::event("camera", json!({"enabled": enabled}));
    });

    let weak = Rc::downgrade(&ui);
    chat_button.connect_toggled(move |button| {
        let Some(ui) = weak.upgrade() else { return };
        ui.borrow().chat_panel.set_visible(button.is_active());
    });

    let weak = Rc::downgrade(&ui);
    chat_entry.connect_activate(move |entry| {
        let text = entry.text().to_string();
        if text.trim().is_empty() {
            return;
        }
        let thread = {
            let state = weak.upgrade();
            let Some(state) = state else { return };
            state.borrow().thread.clone()
        };
        if thread.is_empty() {
            protocol::event("error", json!({"message": "chat needs a joined meeting"}));
            return;
        }
        entry.set_text("");
        std::thread::spawn(move || match crate::chat::send(&thread, &text) {
            Ok(_) => match crate::chat::read(&thread, 50) {
                Ok(value) => protocol::event("chat", value),
                Err(error) => protocol::event("error", json!({"message": error})),
            },
            Err(error) => protocol::event("error", json!({"message": error})),
        });
    });

    let weak = Rc::downgrade(&ui);
    let leave_sender = sender.clone();
    leave_button.connect_clicked(move |_| {
        let Some(ui) = weak.upgrade() else { return };
        let joined = ui.borrow().joined;
        if !joined {
            ui.borrow().window.close();
            return;
        }
        let sender = leave_sender.clone();
        std::thread::spawn(move || {
            let response = parse(&ostmac_core::calls::call_end_json());
            protocol::event("ended", json!({"reason": "left"}));
            sender
                .send(AppEvent::Ended {
                    reason: "left".to_string(),
                })
                .ok();
            if response.get("ok").and_then(Value::as_bool) != Some(true) {
                protocol::event(
                    "error",
                    json!({"message": "leave failed", "response": response}),
                );
            }
        });
    });

    let weak = Rc::downgrade(&ui);
    window.connect_close_request(move |_| {
        if let Some(ui) = weak.upgrade() {
            let joined = ui.borrow().joined;
            if joined {
                std::thread::spawn(|| {
                    let _ = ostmac_core::calls::call_end_json();
                });
            }
        }
        return glib::Propagation::Proceed;
    });

    return ui;
}

fn reply_result(id: Option<u64>, raw: &str) {
    let data = parse(raw);
    let ok = data.get("ok").and_then(Value::as_bool);
    if ok == Some(false) {
        let code = data
            .get("error")
            .and_then(Value::as_str)
            .unwrap_or("action");
        let message = data
            .get("detail")
            .or_else(|| data.get("message"))
            .and_then(Value::as_str)
            .unwrap_or("action failed");
        protocol::fail(id, code, message);
        return;
    }
    protocol::reply(id, data);
}

fn with_ui(ui: Option<&Rc<RefCell<Ui>>>, action: impl FnOnce(&mut Ui)) {
    if let Some(state) = ui {
        action(&mut state.borrow_mut());
    }
}

fn is_joined(ui: Option<&Rc<RefCell<Ui>>>) -> bool {
    return ui.map(|state| state.borrow().joined).unwrap_or(false);
}

fn meeting_thread(ui: Option<&Rc<RefCell<Ui>>>, request: &Request) -> String {
    if let Some(thread) = request.text("thread") {
        return thread.to_string();
    }
    return ui
        .map(|state| state.borrow().thread.clone())
        .unwrap_or_default();
}

pub fn dispatch(ui: Option<&Rc<RefCell<Ui>>>, sender: &Sender<AppEvent>, request: Request) {
    let id = request.id;
    match request.action.as_str() {
        "ping" => protocol::reply(id, json!({"pong": true})),
        "status" => protocol::reply(id, parse(&ostmac_core::calls::call_status_json())),
        "media" => protocol::reply(id, parse(&ostmac_core::live::call_media_json())),
        "roster" => protocol::reply(id, parse(&ostmac_core::calls::call_roster_json())),
        "self-test" => protocol::reply(id, parse(&ostmac_core::av::call_dry_run_json())),
        "mute" => {
            let muted = request.flag("value", true);
            let raw = ostmac_core::live::call_mute_json(muted);
            let button = ui.map(|value| value.borrow().mute_button.clone());
            with_ui(ui, |state| {
                state.muted = muted;
                state
                    .mute_button
                    .set_label(if muted { "Unmute" } else { "Mute" });
            });
            if let Some(button) = button {
                button.set_active(muted);
            }
            reply_result(id, &raw);
        }
        "camera" => {
            let enabled = request.flag("value", true);
            CAMERA_ENABLED.store(enabled, Ordering::Relaxed);
            let button = ui.map(|value| value.borrow().camera_button.clone());
            with_ui(ui, |state| {
                state.camera = enabled;
            });
            if let Some(button) = button {
                button.set_active(enabled);
            }
            protocol::event("camera", json!({"enabled": enabled}));
            protocol::reply(id, json!({"camera": enabled}));
        }
        "chat-read" => {
            let limit = request.count("limit", 50);
            let thread = meeting_thread(ui, &request);
            if thread.is_empty() {
                protocol::fail(id, "no_meeting", "chat needs a joined meeting thread");
                return;
            }
            std::thread::spawn(move || match crate::chat::read(&thread, limit) {
                Ok(value) => {
                    protocol::event("chat", value.clone());
                    protocol::reply(id, value);
                }
                Err(error) => protocol::fail(id, "chat", &error),
            });
        }
        "chat-send" => {
            let text = request.required_text("text").map(str::to_string);
            let Ok(text) = text else {
                protocol::fail(id, "params", "text is required");
                return;
            };
            let thread = meeting_thread(ui, &request);
            if thread.is_empty() {
                protocol::fail(id, "no_meeting", "chat needs a joined meeting thread");
                return;
            }
            std::thread::spawn(move || match crate::chat::send(&thread, &text) {
                Ok(value) => protocol::reply(id, value),
                Err(error) => protocol::fail(id, "chat", &error),
            });
        }
        "admit" | "deny" => {
            let mri = request.required_text("mri").map(str::to_string);
            let Ok(mri) = mri else {
                protocol::fail(id, "params", "mri is required");
                return;
            };
            let name = request.text("name").unwrap_or("").to_string();
            let deny = request.action == "deny";
            std::thread::spawn(move || {
                let raw = if deny {
                    ostmac_core::calls::call_lobby_deny_json(&mri, &name)
                } else {
                    ostmac_core::calls::call_lobby_admit_json(&mri, &name)
                };
                reply_result(id, &raw);
            });
        }
        "admit-all" => {
            std::thread::spawn(move || {
                let raw = ostmac_core::calls::call_lobby_admit_all_json();
                reply_result(id, &raw);
            });
        }
        "join" => {
            if is_joined(ui) {
                protocol::fail(id, "state", "already joined");
                return;
            }
            let thread_id = request.required_text("thread_id").map(str::to_string);
            let Ok(thread_id) = thread_id else {
                protocol::fail(id, "params", "thread_id is required");
                return;
            };
            let params = json!({
                "thread_id": thread_id,
                "message_id": request.text("message_id").unwrap_or(""),
                "organizer_oid": request.text("organizer_oid"),
                "tenant_id": request.text("tenant_id"),
                "video": request.flag("video", true),
            });
            let video = request.flag("video", true);
            let button = ui.map(|value| value.borrow().camera_button.clone());
            with_ui(ui, |state| {
                state.status.set_text("joining…");
                state.thread = thread_id.clone();
                state.camera = video;
            });
            if let Some(button) = button {
                button.set_active(video);
            }
            CAMERA_ENABLED.store(video, Ordering::Relaxed);
            protocol::event("state", json!({"state": "joining"}));
            let sender = sender.clone();
            std::thread::spawn(move || {
                let raw = ostmac_core::calls::call_join_meeting_json(&params.to_string(), 60);
                let parsed = parse(&raw);
                let ok = parsed
                    .get("accepted")
                    .and_then(Value::as_bool)
                    .unwrap_or(false);
                if ok && video {
                    crate::start_camera();
                }
                let detail = parsed
                    .get("rejection")
                    .and_then(Value::as_str)
                    .map(str::to_string)
                    .or_else(|| {
                        parsed
                            .get("call")
                            .and_then(|call| call.get("detail"))
                            .and_then(Value::as_str)
                            .map(str::to_string)
                    })
                    .unwrap_or_default();
                protocol::reply(id, parsed);
                protocol::event(
                    "state",
                    json!({"state": if ok { "joined" } else { "failed" }, "detail": detail}),
                );
                sender.send(AppEvent::Joined { ok, detail }).ok();
            });
        }
        "leave" => {
            let reason = "left";
            let sender = sender.clone();
            std::thread::spawn(move || {
                let raw = ostmac_core::calls::call_end_json();
                reply_result(id, &raw);
                protocol::event("ended", json!({"reason": reason}));
                sender
                    .send(AppEvent::Ended {
                        reason: reason.to_string(),
                    })
                    .ok();
            });
        }
        "end-meeting" => {
            protocol::fail(
                id,
                "unsupported",
                "organizer end-meeting signaling is not implemented",
            );
        }
        "shutdown" => {
            protocol::reply(id, json!({"bye": true}));
            protocol::event("ended", json!({"reason": "shutdown"}));
            std::process::exit(0);
        }
        other => protocol::fail(id, "unknown", &format!("unknown action {other}")),
    }
}

fn apply_event(ui: &Rc<RefCell<Ui>>, event: AppEvent) {
    match event {
        AppEvent::Joined { ok, detail } => {
            let mut state = ui.borrow_mut();
            state.joined = ok;
            state.mute_button.set_sensitive(ok);
            state.camera_button.set_sensitive(ok);
            if ok {
                state.status.set_text("joined");
            } else {
                let text = if detail.is_empty() {
                    "join failed".to_string()
                } else {
                    detail
                };
                state.status.set_text(&text);
            }
        }
        AppEvent::Ended { reason } => {
            let mut state = ui.borrow_mut();
            state.joined = false;
            state.status.set_text(&format!("ended ({reason})"));
            state.window.close();
        }
    }
}

pub fn run(
    command_rx: Receiver<Vec<u8>>,
    event_rx: Receiver<AppEvent>,
    event_tx: Sender<AppEvent>,
) {
    let application = gtk::Application::builder()
        .application_id("io.teamscli.call")
        .flags(gtk::gio::ApplicationFlags::NON_UNIQUE)
        .build();

    let channels = Rc::new(RefCell::new(Some((command_rx, event_rx, event_tx))));
    application.connect_activate(move |app| {
        let Some((command_rx, event_rx, event_tx)) = channels.borrow_mut().take() else {
            return;
        };
        let ui = build_window(app, event_tx.clone());
        let timer_ui = ui.clone();
        glib::timeout_add_local(Duration::from_millis(40), move || {
            while let Ok(line) = command_rx.try_recv() {
                match serde_json::from_slice::<Request>(&line) {
                    Ok(request) => match request.validate() {
                        Ok(()) => dispatch(Some(&timer_ui), &event_tx, request),
                        Err((code, message)) => protocol::fail(request.id, code, &message),
                    },
                    Err(error) => protocol::fail(None, "arg", &error.to_string()),
                }
            }
            while let Ok(event) = event_rx.try_recv() {
                apply_event(&timer_ui, event);
            }
            {
                let mut state = timer_ui.borrow_mut();
                state.update_tiles();
                state.update_preview();
            }
            glib::ControlFlow::Continue
        });

        let roster_ui = ui.clone();
        glib::timeout_add_local(Duration::from_millis(1000), move || {
            let joined = roster_ui.borrow().joined;
            if joined {
                roster_ui.borrow_mut().refresh_roster();
                let media = parse(&ostmac_core::live::call_media_json());
                let running = media
                    .get("media")
                    .and_then(|m| m.get("running"))
                    .and_then(Value::as_bool)
                    .unwrap_or(false);
                let tiles = roster_ui.borrow().order.len();
                let label = if running {
                    format!("connected · {tiles} video sources")
                } else {
                    "connected · media idle".to_string()
                };
                roster_ui.borrow().status.set_text(&label);
            }
            glib::ControlFlow::Continue
        });

        let chat_ui = ui.clone();
        glib::timeout_add_local(Duration::from_millis(5000), move || {
            let joined = chat_ui.borrow().joined;
            let thread = chat_ui.borrow().thread.clone();
            if joined
                && !thread.is_empty()
                && let Ok(value) = crate::chat::read(&thread, 50)
            {
                let rows = value
                    .get("messages")
                    .and_then(Value::as_array)
                    .cloned()
                    .unwrap_or_default();
                chat_ui.borrow_mut().append_chat(&rows);
            }
            glib::ControlFlow::Continue
        });

        let window = ui.borrow().window.clone();
        window.present();
        protocol::event("hello", json!({"protocol": protocol::PROTOCOL, "ui": true}));
    });

    application.run_with_args::<&str>(&[]);
}
