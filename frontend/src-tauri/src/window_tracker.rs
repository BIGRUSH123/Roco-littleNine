use std::sync::{
    atomic::{AtomicBool, Ordering},
    Arc, Mutex,
};
use std::thread;
use std::time::Duration;
use tauri::{PhysicalPosition, PhysicalSize, WebviewWindow};

#[cfg(windows)]
use windows::Win32::{
    Foundation::{BOOL, HWND, LPARAM, POINT, RECT},
    Graphics::Gdi::ClientToScreen,
    UI::WindowsAndMessaging::{
        EnumWindows, GetClientRect, GetForegroundWindow, GetSystemMetrics, GetWindowTextLengthW,
        GetWindowTextW, IsIconic, IsWindow, IsWindowVisible, SetForegroundWindow, SM_CXSCREEN,
        SM_CYSCREEN,
    },
};

#[derive(Clone, Copy, PartialEq, Eq)]
struct OverlayBounds {
    x: i32,
    y: i32,
    width: u32,
    height: u32,
    visible: bool,
}

#[cfg(windows)]
struct FindCtx {
    keyword: String,
    exclude_hwnd: Option<HWND>,
    candidates: Vec<(i32, HWND)>,
}

#[cfg(windows)]
fn get_window_title(hwnd: HWND) -> String {
    unsafe {
        let len = GetWindowTextLengthW(hwnd);
        if len <= 0 {
            return String::new();
        }
        let mut buf = vec![0u16; (len + 1) as usize];
        let copied = GetWindowTextW(hwnd, &mut buf);
        String::from_utf16_lossy(&buf[..copied as usize])
    }
}

#[cfg(windows)]
fn is_likely_non_game_window(title: &str) -> bool {
    const NON_GAME_MARKERS: [&str; 7] = [
        "Google Chrome",
        "Microsoft Edge",
        "Mozilla Firefox",
        "Visual Studio Code",
        "Cursor",
        "Obsidian",
        "Notepad",
    ];
    NON_GAME_MARKERS.iter().any(|m| title.contains(m))
}

#[cfg(windows)]
unsafe extern "system" fn enum_windows_proc(hwnd: HWND, lparam: LPARAM) -> BOOL {
    let ctx = &mut *(lparam.0 as *mut FindCtx);
    if ctx.exclude_hwnd == Some(hwnd) || !IsWindowVisible(hwnd).as_bool() {
        return BOOL(1);
    }
    let title = get_window_title(hwnd);
    if title.is_empty() || !title.contains(&ctx.keyword) {
        return BOOL(1);
    }
    if get_client_screen_rect(hwnd).is_none() {
        return BOOL(1);
    }
    let mut score = 0;
    if title == ctx.keyword {
        score += 100;
    } else if title.starts_with(&ctx.keyword) {
        score += 50;
    } else {
        score += 20;
    }
    if is_likely_non_game_window(&title) {
        score -= 80;
    }
    ctx.candidates.push((score, hwnd));
    BOOL(1)
}

#[cfg(windows)]
fn find_game_window(title_keyword: &str, exclude_hwnd: Option<HWND>) -> Option<HWND> {
    let mut ctx = FindCtx {
        keyword: title_keyword.to_string(),
        exclude_hwnd,
        candidates: Vec::new(),
    };
    unsafe {
        let _ = EnumWindows(
            Some(enum_windows_proc),
            LPARAM(&mut ctx as *mut _ as isize),
        );
    }
    ctx.candidates
        .into_iter()
        .max_by_key(|(score, _)| *score)
        .map(|(_, hwnd)| hwnd)
}

#[cfg(windows)]
fn get_client_screen_rect(hwnd: HWND) -> Option<(i32, i32, u32, u32)> {
    unsafe {
        if !IsWindow(hwnd).as_bool()
            || !IsWindowVisible(hwnd).as_bool()
            || IsIconic(hwnd).as_bool()
        {
            return None;
        }
        let mut rect = RECT::default();
        if GetClientRect(hwnd, &mut rect).is_err() {
            return None;
        }
        let width = (rect.right - rect.left).max(0) as u32;
        let height = (rect.bottom - rect.top).max(0) as u32;
        if width < 100 || height < 100 {
            return None;
        }
        let mut top_left = POINT { x: 0, y: 0 };
        if !ClientToScreen(hwnd, &mut top_left).as_bool() {
            return None;
        }
        Some((top_left.x, top_left.y, width, height))
    }
}

#[cfg(windows)]
fn get_primary_screen_bounds() -> (i32, i32, u32, u32) {
    unsafe {
        let w = GetSystemMetrics(SM_CXSCREEN).max(1280) as u32;
        let h = GetSystemMetrics(SM_CYSCREEN).max(720) as u32;
        (0, 0, w, h)
    }
}

/// 启动后台追踪线程，将覆盖层吸附到目标游戏客户区
pub fn spawn_tracker(
    overlay: WebviewWindow,
    target_title: Arc<Mutex<String>>,
    interactive_mode: Arc<AtomicBool>,
) {
    #[cfg(windows)]
    thread::spawn(move || {
        let mut target_hwnd: Option<HWND> = None;
        let mut last_keyword = String::new();
        let mut last_state: Option<OverlayBounds> = None;
        let mut was_interactive = interactive_mode.load(Ordering::Relaxed);

        let overlay_hwnd = overlay.hwnd().ok().map(|h| HWND(h.0 as *mut _));

        loop {
            let keyword = target_title
                .lock()
                .map(|g| g.clone())
                .unwrap_or_else(|_| "洛克王国".to_string());

            let keyword_changed = keyword != last_keyword;
            let valid = !keyword_changed
                && target_hwnd
                    .map(|h| unsafe {
                        IsWindow(h).as_bool()
                            && IsWindowVisible(h).as_bool()
                            && get_window_title(h).contains(&keyword)
                    })
                    .unwrap_or(false);

            if !valid {
                target_hwnd = find_game_window(&keyword, overlay_hwnd);
                last_keyword = keyword;
            }

            let is_interactive = interactive_mode.load(Ordering::Relaxed);
            let entered_interactive = !was_interactive && is_interactive;
            let exited_interactive = was_interactive && !is_interactive;
            was_interactive = is_interactive;

            let next_state = match target_hwnd.and_then(get_client_screen_rect) {
                Some((x, y, width, height)) => {
                    let fg = unsafe { GetForegroundWindow() };
                    let is_game_fg = target_hwnd.map(|h| h == fg).unwrap_or(false);
                    // 无论是否处于交互模式，只要覆盖层本身持有前台焦点就不应自隐藏，彻底杜绝 hide↔show 30Hz 闪烁
                    let is_overlay_fg = overlay_hwnd.map(|h| h == fg).unwrap_or(false);
                    OverlayBounds {
                        x,
                        y,
                        width,
                        height,
                        visible: is_interactive || is_game_fg || is_overlay_fg,
                    }
                }
                None if is_interactive => {
                    // 未找到目标游戏窗口或游戏已最小化时，按 Alt+Q 仍应允许呼出主屏悬浮层以修改配置或预览示例
                    let (x, y, width, height) = get_primary_screen_bounds();
                    OverlayBounds {
                        x,
                        y,
                        width,
                        height,
                        visible: true,
                    }
                }
                None => OverlayBounds {
                    x: 0,
                    y: 0,
                    width: 0,
                    height: 0,
                    visible: false,
                },
            };

            let mut just_shown = false;
            if last_state != Some(next_state) {
                if next_state.visible {
                    let _ =
                        overlay.set_position(PhysicalPosition::new(next_state.x, next_state.y));
                    let _ = overlay.set_size(PhysicalSize::new(next_state.width, next_state.height));
                    if last_state.map(|s| !s.visible).unwrap_or(true) {
                        // 必须走 Tauri 的 overlay.show()，确保 WebView2 的 IsVisible(true) 同步恢复
                        let _ = overlay.show();
                        just_shown = true;
                    }
                } else if last_state.map(|s| s.visible).unwrap_or(true) {
                    let _ = overlay.hide();
                }
                last_state = Some(next_state);
            }

            if entered_interactive && next_state.visible {
                let _ = overlay.set_focus();
            } else if (exited_interactive || (just_shown && !is_interactive)) && next_state.visible {
                // 退出配置栏或非交互态重新显示后，主动把前台焦点还给游戏窗口
                if let Some(game_hwnd) = target_hwnd {
                    unsafe {
                        let _ = SetForegroundWindow(game_hwnd);
                    }
                }
            }

            thread::sleep(Duration::from_millis(33));
        }
    });
}
