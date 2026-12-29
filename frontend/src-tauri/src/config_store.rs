use serde::{Deserialize, Serialize};
use std::collections::HashMap;
use std::fs;
use std::path::PathBuf;
use tauri::{AppHandle, Manager};

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SlotCoord {
    pub slot: u8,
    pub key_label: String,
    pub rx: f64,
    pub ry: f64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct HudCoord {
    pub rx: f64,
    pub ry: f64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ActionCoord {
    pub key: String,
    pub label: String,
    pub rx: f64,
    pub ry: f64,
}

fn default_extra_slots() -> Vec<ActionCoord> {
    vec![
        ActionCoord { key: "gather".into(), label: "聚能".into(), rx: 14.0, ry: 88.0 },
        ActionCoord { key: "item".into(), label: "道具".into(), rx: 24.0, ry: 88.0 },
        ActionCoord { key: "switch".into(), label: "换宠".into(), rx: 34.0, ry: 88.0 },
    ]
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct AspectLayout {
    pub slots: Vec<SlotCoord>,
    #[serde(default = "default_extra_slots")]
    pub extra_slots: Vec<ActionCoord>,
    pub hud_pos: HudCoord,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct OverlayConfig {
    pub api_base: String,
    pub session_id: String,
    pub target_title: String,
    pub poll_ms: u64,
    pub layouts: HashMap<String, AspectLayout>,
}

impl Default for AspectLayout {
    fn default() -> Self {
        Self {
            slots: vec![
                SlotCoord { slot: 0, key_label: "1".into(), rx: 63.5, ry: 81.5 },
                SlotCoord { slot: 1, key_label: "2".into(), rx: 71.5, ry: 81.5 },
                SlotCoord { slot: 2, key_label: "3".into(), rx: 79.5, ry: 81.5 },
                SlotCoord { slot: 3, key_label: "4".into(), rx: 87.5, ry: 81.5 },
            ],
            extra_slots: default_extra_slots(),
            hud_pos: HudCoord { rx: 50.0, ry: 5.5 },
        }
    }
}

impl Default for OverlayConfig {
    fn default() -> Self {
        let mut layouts = HashMap::new();
        layouts.insert("16:9".to_string(), AspectLayout::default());
        Self {
            api_base: "http://127.0.0.1:8000".to_string(),
            session_id: String::new(),
            target_title: "洛克王国".to_string(),
            poll_ms: 800,
            layouts,
        }
    }
}

pub fn config_file_path(app: &AppHandle) -> Result<PathBuf, String> {
    let dir = app.path().app_config_dir().map_err(|e| e.to_string())?;
    fs::create_dir_all(&dir).map_err(|e| e.to_string())?;
    Ok(dir.join("overlay-config.json"))
}

pub fn load_config(app: &AppHandle) -> Result<OverlayConfig, String> {
    let path = config_file_path(app)?;
    if !path.exists() {
        let defaults = OverlayConfig::default();
        let _ = save_config(app, &defaults);
        return Ok(defaults);
    }
    let raw = fs::read_to_string(&path).map_err(|e| e.to_string())?;
    serde_json::from_str::<OverlayConfig>(&raw).or_else(|_| Ok(OverlayConfig::default()))
}

pub fn save_config(app: &AppHandle, config: &OverlayConfig) -> Result<(), String> {
    let path = config_file_path(app)?;
    let tmp_path = path.with_extension("json.tmp");
    let json = serde_json::to_string_pretty(config).map_err(|e| e.to_string())?;
    fs::write(&tmp_path, json).map_err(|e| e.to_string())?;
    fs::rename(&tmp_path, &path).map_err(|e| e.to_string())?;
    Ok(())
}
