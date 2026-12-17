// loadq queue window. The window shows `loadq status --json` and steers the queue through loadq's own
// commands (bump - one entry or a whole project / session -, start-now, cancel, pause, resume, set-floor); it never writes the queue's state itself, so every
// change goes through the same checks and trace as the command line. Every child runs hidden. One copy only:
// starting it again brings the open window forward. Closing the window keeps it in the tray (finish alerts go on);
// Quit in the tray menu ends it.
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use std::path::PathBuf;
use std::process::Command;
use tauri::menu::{Menu, MenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{Emitter, Manager, WindowEvent};

#[cfg(windows)]
use std::os::windows::process::CommandExt;

/// No console window for any child process (winapi CREATE_NO_WINDOW).
#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

/// The loadq script: LOADQ_SCRIPT if set, else the installed copy in %LOCALAPPDATA%\loadq\app.
fn script() -> PathBuf {
    if let Ok(p) = std::env::var("LOADQ_SCRIPT") {
        if !p.is_empty() {
            return PathBuf::from(p);
        }
    }
    let base = std::env::var("LOCALAPPDATA").unwrap_or_default();
    PathBuf::from(base).join("loadq").join("app").join("loadq.py")
}

/// What runs loadq: LOADQ_EXE (a standalone loadq.exe) if set or installed beside this window, else Python + script.
fn launcher() -> (String, Vec<String>) {
    if let Ok(p) = std::env::var("LOADQ_EXE") {
        if !p.is_empty() {
            return (p, vec![]);
        }
    }
    if std::env::var("LOADQ_SCRIPT").map(|s| s.is_empty()).unwrap_or(true) {
        if let Ok(me) = std::env::current_exe() {
            let side = me.with_file_name("loadq.exe");
            if side.exists() {
                return (side.display().to_string(), vec![]);
            }
        }
    }
    let py = std::env::var("LOADQ_PYTHON").ok().filter(|s| !s.is_empty()).unwrap_or_else(|| "python".into());
    (py, vec![script().display().to_string()])
}

fn run(args: &[String]) -> Result<(i32, String, String), String> {
    let (exe, pre) = launcher();
    if pre.len() == 1 && !PathBuf::from(&pre[0]).exists() {
        return Err(format!("loadq not found at {} (set LOADQ_SCRIPT or LOADQ_EXE)", pre[0]));
    }
    let mut cmd = Command::new(&exe);
    cmd.args(&pre).args(args).env("PYTHONIOENCODING", "utf-8");
    // Whatever the window does, the person at the window did it: never act as a Claude Code session, even when
    // the window was started from a session's terminal (a cancel from the window must count as the user's).
    cmd.env_remove("CLAUDE_CODE_SESSION_ID").env_remove("CLAUDE_PID");
    #[cfg(windows)]
    cmd.creation_flags(CREATE_NO_WINDOW);
    let out = cmd.output().map_err(|e| format!("could not start {exe}: {e}"))?;
    Ok((
        out.status.code().unwrap_or(-1),
        String::from_utf8_lossy(&out.stdout).into_owned(),
        String::from_utf8_lossy(&out.stderr).into_owned(),
    ))
}

async fn run_json(args: Vec<String>) -> Result<String, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let (rc, out, err) = run(&args)?;
        if rc != 0 || out.trim().is_empty() {
            return Err(format!("loadq {} failed (exit {rc}): {}", args.join(" "), err.trim()));
        }
        Ok(out)
    })
    .await
    .map_err(|e| e.to_string())?
}

/// An entry id, ticket or `#hash` as loadq prints them: nothing else reaches the command line. The first character
/// is a letter, digit or `#`, so an id can never read as an option (`--help`, `-x`).
fn safe_id(s: &str) -> bool {
    let first_ok = s.chars().next().is_some_and(|c| c.is_ascii_alphanumeric() || c == '#');
    first_ok && s.len() <= 64 && s.chars().all(|c| c.is_ascii_alphanumeric() || c == '-' || c == '_' || c == '#')
}

/// The loadq arguments for a whole project's or session's priority, set or cleared through one queue entry:
/// `bump <id> --project|--session (--prio P | --clear)`. Only a loadq id, a known scope and a known level pass.
fn level_args(id: &str, scope: &str, prio: Option<&str>, clear: bool) -> Result<Vec<String>, String> {
    if !safe_id(id) {
        return Err("not a queue entry id".into());
    }
    if scope != "project" && scope != "session" {
        return Err("unknown scope".into());
    }
    let mut args = vec!["bump".to_string(), id.to_string(), format!("--{scope}")];
    if clear {
        args.push("--clear".into());
    } else {
        let p = prio.unwrap_or("interactive");
        if !["interactive", "normal", "batch"].contains(&p) {
            return Err("unknown priority".into());
        }
        args.push("--prio".into());
        args.push(p.into());
    }
    Ok(args)
}

/// The loadq arguments for the Priorities tab: a project named by its absolute folder, or a session by its id,
/// set or cleared directly (`bump --project <folder>` / `bump --session <id>`). A folder must start with a drive
/// (`C:\\` or `C:/`) and hold no control character or quote, so it can never read as an option; a session must be
/// a session id (8-4-4-4-12 hex).
fn level_target_args(scope: &str, target: &str, prio: Option<&str>, clear: bool, hours: Option<f64>)
    -> Result<Vec<String>, String> {
    let ok = match scope {
        "project" => {
            let b = target.as_bytes();
            target.len() >= 3 && target.len() <= 400 && b[0].is_ascii_alphabetic() && b[1] == b':'
                && (b[2] == b'\\' || b[2] == b'/') && !target.chars().any(|c| c.is_control() || c == '"')
        }
        "session" => {
            let parts: Vec<&str> = target.split('-').collect();
            parts.iter().map(|p| p.len()).collect::<Vec<_>>() == vec![8, 4, 4, 4, 12]
                && parts.iter().all(|p| p.chars().all(|c| c.is_ascii_hexdigit()))
        }
        _ => return Err("unknown scope".into()),
    };
    if !ok {
        return Err(format!("not a {scope}"));
    }
    let mut args = vec!["bump".to_string(), format!("--{scope}"), target.to_string()];
    if clear {
        args.push("--clear".into());
    } else {
        let p = prio.unwrap_or("interactive");
        if !["interactive", "normal", "batch"].contains(&p) {
            return Err("unknown priority".into());
        }
        args.push("--prio".into());
        args.push(p.into());
        if let Some(h) = hours {
            // a priority that ends by itself: 0.25 h to a week
            if !(0.25..=168.0).contains(&h) {
                return Err("a timed priority lasts 0.25-168 hours".into());
            }
            args.push("--hours".into());
            args.push(format!("{h}"));
        }
    }
    Ok(args)
}

#[cfg(test)]
mod tests {
    use super::{level_args, level_target_args, safe_id};

    #[test]
    fn level_target_args_takes_only_a_drive_folder_or_a_session_id() {
        assert_eq!(level_target_args("project", r"D:\work\proj", Some("batch"), false, None).unwrap(),
                   vec!["bump", "--project", r"D:\work\proj", "--prio", "batch"]);
        assert_eq!(level_target_args("project", "c:/p/x", None, true, None).unwrap(),
                   vec!["bump", "--project", "c:/p/x", "--clear"]);
        let sid = "11111111-2222-3333-4444-555555555555";
        assert_eq!(level_target_args("session", sid, None, false, None).unwrap(),
                   vec!["bump", "--session", sid, "--prio", "interactive"]);
        for bad in ["--help", "-x", "proj", r"\\server\share", "C:", "C:x", "C:\\a\"b", "C:\\a\nb"] {
            assert!(level_target_args("project", bad, None, false, None).is_err(), "{bad} should be refused");
        }
        for bad in ["--help", "1111111-2222-3333-4444-555555555555", "1111111g-2222-3333-4444-555555555555", ""] {
            assert!(level_target_args("session", bad, None, false, None).is_err(), "{bad} should be refused");
        }
        assert!(level_target_args("folder", r"C:\x", None, false, None).is_err());
        assert!(level_target_args("project", r"C:\x", Some("urgent"), false, None).is_err());
        assert_eq!(level_target_args("session", sid, Some("interactive"), false, Some(2.0)).unwrap(),
                   vec!["bump", "--session", sid, "--prio", "interactive", "--hours", "2"]);
        for bad in [0.0, -1.0, 169.0, f64::NAN] {
            assert!(level_target_args("session", sid, None, false, Some(bad)).is_err(), "{bad} h should be refused");
        }
    }

    #[test]
    fn level_args_builds_only_known_scopes_and_levels() {
        assert_eq!(level_args("0123456789ab", "project", None, false).unwrap(),
                   vec!["bump", "0123456789ab", "--project", "--prio", "interactive"]);
        assert_eq!(level_args("0123456789ab", "session", Some("batch"), false).unwrap(),
                   vec!["bump", "0123456789ab", "--session", "--prio", "batch"]);
        assert_eq!(level_args("0123456789ab", "project", None, true).unwrap(),
                   vec!["bump", "0123456789ab", "--project", "--clear"]);
        assert!(level_args("--help", "project", None, false).is_err());
        assert!(level_args("0123456789ab", "folder", None, false).is_err());
        assert!(level_args("0123456789ab", "project", Some("urgent"), false).is_err());
    }

    #[test]
    fn safe_id_takes_loadq_ids_and_refuses_options() {
        for ok in ["0123456789ab", "de53fa3f63b0-ee9ffc", "#de53fa3f", "abc_def"] {
            assert!(safe_id(ok), "{ok} should pass");
        }
        let long = "a".repeat(65);
        for bad in ["", "--help", "-x", "_x", "a b", "a;b", long.as_str()] {
            assert!(!safe_id(bad), "{bad} should be refused");
        }
    }
}

#[tauri::command]
async fn status() -> Result<String, String> {
    run_json(vec!["status".into(), "--json".into()]).await
}

#[tauri::command]
async fn detail(id: String) -> Result<String, String> {
    if !safe_id(&id) {
        return Err("not a queue entry id".into());
    }
    run_json(vec!["detail".into(), id, "--json".into()]).await
}

#[tauri::command]
async fn analyze() -> Result<String, String> {
    run_json(vec!["analyze".into(), "--json".into()]).await
}

#[tauri::command]
async fn history(n: u32) -> Result<String, String> {
    run_json(vec!["history".into(), "--json".into(), "--n".into(), n.min(2000).to_string()]).await
}

/// One queue action. Returns what loadq printed, so the window shows loadq's own words.
#[tauri::command]
async fn act(verb: String, id: Option<String>, prio: Option<String>, hours: Option<f64>, gb: Option<f64>,
             scope: Option<String>, clear: Option<bool>, target: Option<String>) -> Result<String, String> {
    let mut args: Vec<String> = vec![];
    match verb.as_str() {
        "level-of" => {
            args = level_target_args(&scope.unwrap_or_default(), &target.unwrap_or_default(), prio.as_deref(),
                                     clear.unwrap_or(false), hours)?;
        }
        "level" => {
            args = level_args(&id.unwrap_or_default(), &scope.unwrap_or_default(), prio.as_deref(), clear.unwrap_or(false))?;
        }
        "bump" | "start-now" | "cancel" => {
            let id = id.unwrap_or_default();
            if !safe_id(&id) {
                return Err("not a queue entry id".into());
            }
            args.push(verb.clone());
            args.push(id);
            if verb == "bump" {
                if let Some(p) = prio {
                    if !["interactive", "normal", "batch"].contains(&p.as_str()) {
                        return Err("unknown priority".into());
                    }
                    args.push("--prio".into());
                    args.push(p);
                }
            }
        }
        "pause" => {
            args.push("pause".into());
            if let Some(h) = hours {
                if !(h > 0.0 && h <= 24.0) {
                    return Err("pause takes 0-24 hours".into());
                }
                args.push("--hours".into());
                args.push(format!("{h}"));
            }
        }
        "resume" => args.push("resume".into()),
        "set-floor" => {
            let g = gb.unwrap_or(-1.0);
            if !(g >= 0.5 && g <= 256.0) {
                return Err("the floor is 0.5 - 256 GB".into());
            }
            args.push("set-floor".into());
            args.push(format!("{g}"));
        }
        "set-tokens" => {
            // loadq itself refuses more than the machine's logical processors; this only keeps the argument sane
            let n = gb.unwrap_or(-1.0);
            if !(n >= 1.0 && n <= 1024.0 && n.fract() == 0.0) {
                return Err("CPU tokens are a whole number from 1".into());
            }
            args.push("set-tokens".into());
            args.push(format!("{}", n as u32));
        }
        _ => return Err("unknown action".into()),
    }
    tauri::async_runtime::spawn_blocking(move || {
        let (rc, out, err) = run(&args)?;
        let text = format!("{}{}", out.trim(), if err.trim().is_empty() { String::new() } else { format!("\n{}", err.trim()) });
        if rc == 0 { Ok(text) } else { Err(text) }
    })
    .await
    .map_err(|e| e.to_string())?
}

#[tauri::command]
fn where_loadq() -> String {
    let (exe, pre) = launcher();
    format!("{} {}", exe, pre.join(" "))
}

/// The tray icon's hover text (the window keeps it current: "3 running, 80 waiting").
#[tauri::command]
fn tray_text(app: tauri::AppHandle, text: String) {
    if let Some(t) = app.tray_by_id("main") {
        let _ = t.set_tooltip(Some(text.chars().take(120).collect::<String>()));
    }
}

/// A Windows notification (finish alerts). Toasts never take the keyboard focus.
#[tauri::command]
fn notify(app: tauri::AppHandle, title: String, body: String) -> Result<(), String> {
    use tauri_plugin_notification::NotificationExt;
    app.notification()
        .builder()
        .title(title.chars().take(80).collect::<String>())
        .body(body.chars().take(200).collect::<String>())
        .show()
        .map_err(|e| e.to_string())
}

/// How the launcher asked the window to appear (STARTUPINFO.wShowWindow), if it asked at all. A shortcut set to
/// "Run: Minimized" or a script starting the window in the background passes 2, 6 or 7; then the window opens
/// minimized and never takes the keyboard focus.
#[cfg(windows)]
fn start_minimized() -> bool {
    #[repr(C)]
    struct StartupInfoW {
        cb: u32,
        reserved: *mut u16,
        desktop: *mut u16,
        title: *mut u16,
        x: u32, y: u32, x_size: u32, y_size: u32, x_chars: u32, y_chars: u32, fill: u32,
        flags: u32,
        show_window: u16,
        reserved2_len: u16,
        reserved2: *mut u8,
        std_in: *mut std::ffi::c_void,
        std_out: *mut std::ffi::c_void,
        std_err: *mut std::ffi::c_void,
    }
    extern "system" {
        fn GetStartupInfoW(si: *mut StartupInfoW);
    }
    const STARTF_USESHOWWINDOW: u32 = 1;
    let mut si: StartupInfoW = unsafe { std::mem::zeroed() };
    si.cb = std::mem::size_of::<StartupInfoW>() as u32;
    unsafe { GetStartupInfoW(&mut si) };
    si.flags & STARTF_USESHOWWINDOW != 0 && matches!(si.show_window, 2 | 6 | 7)
}

#[cfg(windows)]
fn show_minimized_no_focus(w: &tauri::WebviewWindow) {
    extern "system" {
        fn ShowWindow(hwnd: *mut std::ffi::c_void, cmd: i32) -> i32;
    }
    const SW_SHOWMINNOACTIVE: i32 = 7;
    if let Ok(h) = w.hwnd() {
        unsafe { ShowWindow(h.0 as *mut std::ffi::c_void, SW_SHOWMINNOACTIVE) };
    }
}

fn bring_forward(app: &tauri::AppHandle) {
    if let Some(w) = app.get_webview_window("main") {
        let _ = w.show();
        let _ = w.unminimize();
        let _ = w.set_focus();
    }
}

fn main() {
    tauri::Builder::default()
        // first: a second start hands over to the open window and exits
        .plugin(tauri_plugin_single_instance::init(|app, _args, _cwd| bring_forward(app)))
        .plugin(tauri_plugin_notification::init())
        .setup(|app| {
            let show = MenuItem::with_id(app, "show", "Show the queue", true, None::<&str>)?;
            let pause = MenuItem::with_id(app, "pause", "Pause new starts 1 h", true, None::<&str>)?;
            let resume = MenuItem::with_id(app, "resume", "Resume", true, None::<&str>)?;
            let quit = MenuItem::with_id(app, "quit", "Quit (alerts stop)", true, None::<&str>)?;
            let menu = Menu::with_items(app, &[&show, &pause, &resume, &quit])?;
            TrayIconBuilder::with_id("main")
                .icon(app.default_window_icon().cloned().expect("icon"))
                .tooltip("loadq")
                .menu(&menu)
                .show_menu_on_left_click(false)
                .on_menu_event(|app, ev| match ev.id().as_ref() {
                    "show" => bring_forward(app),
                    "pause" => { let _ = app.emit("tray-action", "pause"); }
                    "resume" => { let _ = app.emit("tray-action", "resume"); }
                    "quit" => app.exit(0),
                    _ => {}
                })
                .on_tray_icon_event(|tray, ev| {
                    if let TrayIconEvent::Click { button: MouseButton::Left, button_state: MouseButtonState::Up, .. } = ev {
                        bring_forward(tray.app_handle());
                    }
                })
                .build(app)?;
            if let Some(w) = app.get_webview_window("main") {
                #[cfg(windows)]
                if start_minimized() {
                    show_minimized_no_focus(&w);
                    return Ok(());
                }
                let _ = w.show();
                let _ = w.set_focus();
            }
            Ok(())
        })
        .on_window_event(|w, ev| {
            if let WindowEvent::CloseRequested { api, .. } = ev {
                // closing keeps loadq in the tray, so finish alerts go on; Quit in the tray menu ends it
                api.prevent_close();
                let _ = w.hide();
            }
        })
        .invoke_handler(tauri::generate_handler![status, detail, analyze, history, act, where_loadq, tray_text, notify])
        .run(tauri::generate_context!())
        .expect("loadq window failed to start");
}
