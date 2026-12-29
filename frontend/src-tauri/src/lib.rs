mod config_store;
mod window_tracker;

use config_store::OverlayConfig;
use std::sync::{
    atomic::{AtomicBool, Ordering},
    Arc, Mutex,
};
use tauri::{AppHandle, Emitter, Manager, State};
use tauri_plugin_global_shortcut::{Code, GlobalShortcutExt, Modifiers, Shortcut, ShortcutState};

struct OverlayState {
    interactive: Arc<AtomicBool>,
    target_title: Arc<Mutex<String>>,
}

#[tauri::command]
fn set_target_title(title: String, state: State<'_, OverlayState>) {
    let trimmed = title.trim();
    if trimmed.is_empty() {
        return;
    }
    if let Ok(mut guard) = state.target_title.lock() {
        *guard = trimmed.to_string();
    }
}

#[tauri::command]
fn set_interactive_mode(
    enabled: bool,
    app: AppHandle,
    state: State<'_, OverlayState>,
) -> Result<(), String> {
    state.interactive.store(enabled, Ordering::Relaxed);
    if let Some(overlay) = app.get_webview_window("overlay") {
        overlay
            .set_ignore_cursor_events(!enabled)
            .map_err(|e| e.to_string())?;
        overlay
            .emit("overlay-interactive-changed", enabled)
            .map_err(|e| e.to_string())?;
    }
    Ok(())
}

#[tauri::command]
fn load_overlay_config(app: AppHandle) -> Result<OverlayConfig, String> {
    config_store::load_config(&app)
}

#[tauri::command]
fn save_overlay_config(
    config: OverlayConfig,
    app: AppHandle,
    state: State<'_, OverlayState>,
) -> Result<(), String> {
    let trimmed = config.target_title.trim();
    if !trimmed.is_empty() {
        if let Ok(mut guard) = state.target_title.lock() {
            *guard = trimmed.to_string();
        }
    }
    config_store::save_config(&app, &config)
}

#[tauri::command]
fn get_overlay_config_path(app: AppHandle) -> Result<String, String> {
    config_store::config_file_path(&app).map(|p| p.to_string_lossy().to_string())
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    let interactive_flag = Arc::new(AtomicBool::new(false));
    let target_title = Arc::new(Mutex::new("洛克王国".to_string()));

    let interactive_for_setup = interactive_flag.clone();
    let title_for_setup = target_title.clone();

    tauri::Builder::default()
        .manage(OverlayState {
            interactive: interactive_flag,
            target_title,
        })
        .plugin(tauri_plugin_global_shortcut::Builder::new().build())
        .invoke_handler(tauri::generate_handler![
            set_target_title,
            set_interactive_mode,
            load_overlay_config,
            save_overlay_config,
            get_overlay_config_path
        ])
        .setup(move |app| {
            // 启动时先读取本地 JSON，恢复上次保存的吸附窗口标题
            if let Ok(saved) = config_store::load_config(app.handle()) {
                let trimmed = saved.target_title.trim();
                if !trimmed.is_empty() {
                    if let Ok(mut guard) = title_for_setup.lock() {
                        *guard = trimmed.to_string();
                    }
                }
            }

            let overlay = app
                .get_webview_window("overlay")
                .expect("overlay window not found");

            // 启动默认开启鼠标穿透，不拦截游戏点击
            overlay.set_ignore_cursor_events(true)?;

            // 注册全局快捷键 Alt+Q 切换“穿透模式 / 交互校准模式”
            let toggle_hotkey = Shortcut::new(Some(Modifiers::ALT), Code::KeyQ);
            let overlay_for_hotkey = overlay.clone();
            let flag_for_hotkey = interactive_for_setup.clone();

            app.global_shortcut().on_shortcut(
                toggle_hotkey,
                move |_app, _shortcut, event| {
                    if event.state() == ShortcutState::Pressed {
                        let next = !flag_for_hotkey.load(Ordering::Relaxed);
                        flag_for_hotkey.store(next, Ordering::Relaxed);
                        let _ = overlay_for_hotkey.set_ignore_cursor_events(!next);
                        let _ = overlay_for_hotkey.emit("overlay-interactive-changed", next);
                    }
                },
            )?;

            // 注册全局快捷键 Alt+E：快捷声明“当前在场精灵无首领血脉（不可用进化之力）”并立即重算
            let deny_evo_hotkey = Shortcut::new(Some(Modifiers::ALT), Code::KeyE);
            let overlay_for_deny_evo = overlay.clone();
            app.global_shortcut().on_shortcut(
                deny_evo_hotkey,
                move |_app, _shortcut, event| {
                    if event.state() == ShortcutState::Pressed {
                        let _ = overlay_for_deny_evo.emit("overlay-deny-leader-evo", ());
                    }
                },
            )?;

            window_tracker::spawn_tracker(overlay, title_for_setup, interactive_for_setup);

            Ok(())
        })
        .run(tauri::generate_context!())
        .expect("error while running tauri overlay");
}
